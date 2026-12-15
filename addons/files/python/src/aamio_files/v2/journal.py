"""Local SQLite journals. A committed part is the durable staging data and its checksum."""
from contextlib import closing, contextmanager
import json
import shutil
import sqlite3
import time

from .. import accept_rules
from ..files import digest

from .protocol import (DAY, ID, MAX_FILE, Refusal, basename, canonical, check_fields, describe, directory_id,
                       fingerprint, folder, length, plain, publish, require, target_state, unpack, valid_hash)

MAX_ACTIVE = 16
PER_PARTNER = 4
RESERVED_TOTAL = 8 * MAX_FILE
RESERVED_PARTNER = 2 * MAX_FILE
MAX_RECORDS = 512
RETAIN = 7 * DAY


@contextmanager
def opened(root, filename):
    private = root / ".aamio-files-v2"
    private.mkdir(mode=0o700, exist_ok=True)
    folder(private)
    for existing in private.glob(filename + "*"):
        info = existing.lstat()
        require(plain(info) and info.st_nlink == 1 and existing.is_file(), "unsafe_journal")
    with closing(sqlite3.connect(private / filename, timeout=3)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA secure_delete=ON")
        yield db


def outgoing(home, own, peer, item=None, transfer_id=None):
    """Persist the agreement before sending. Never infer an ID from a pathname."""
    with opened(home, "sent.sqlite3") as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS sent (id TEXT PRIMARY KEY, body TEXT, until INTEGER)")
        now = int(time.time())
        db.execute("DELETE FROM sent WHERE until <= ?", (now,))
        if item is not None:
            describe(item, own, peer, now)
            require(db.execute("SELECT count(*) FROM sent").fetchone()[0] < MAX_RECORDS, "journal_full")
            db.execute("INSERT INTO sent VALUES (?, ?, ?)", (item["id"], canonical(item), item["expires"] + RETAIN))
            return item
        valid_hash(transfer_id, ID)
        row = db.execute("SELECT body FROM sent WHERE id=?", (transfer_id,)).fetchone()
        require(row is not None, "unknown")
        item = json.loads(row["body"])
        require(item["sender"] == own and item["receiver"] == peer and item["id"] == transfer_id, "wrong_partner")
        return item


def observe(home, item, state):
    """Remember the last local observation. A later missing reply is never inferred to be a success."""
    with opened(home, "sent.sqlite3") as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS observations (
            id TEXT PRIMARY KEY REFERENCES sent(id) ON DELETE CASCADE, state TEXT, observed INTEGER)""")
        db.execute("INSERT OR REPLACE INTO observations VALUES (?,?,?)", (item["id"], state, int(time.time())))


def history(home, own, peer):
    """Local history is advisory. A fresh status requires contact with the other endpoint."""
    if not (home / ".aamio-files-v2" / "sent.sqlite3").is_file():
        return []
    with opened(home, "sent.sqlite3") as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS observations (
            id TEXT PRIMARY KEY REFERENCES sent(id) ON DELETE CASCADE, state TEXT, observed INTEGER)""")
        rows = db.execute("""SELECT body, state, observed FROM sent LEFT JOIN observations USING(id)
                             WHERE until > ? ORDER BY sent.rowid DESC""", (int(time.time()),))
        entries = []
        for row in rows:
            item = json.loads(row["body"])
            if item["sender"] == own and item["receiver"] == peer:
                entries.append({"id": item["id"], "name": item["name"], "sha256": item["sha256"],
                                "last_seen": row["state"] or "unknown", "observed": row["observed"]})
        return entries


def remember_plan(home, plan, local):
    """Keep only two digests and a deadline. The receiver does not need this feature."""
    with opened(home, "plans.sqlite3") as db, db:
        now = int(time.time())
        db.execute("""CREATE TABLE IF NOT EXISTS plans (
            plan TEXT PRIMARY KEY, local TEXT NOT NULL, until INTEGER NOT NULL)""")
        db.execute("DELETE FROM plans WHERE until <= ?", (now,))
        db.execute("INSERT OR REPLACE INTO plans VALUES (?,?,?)", (plan, local, now + DAY))
        db.execute("DELETE FROM plans WHERE rowid NOT IN (SELECT rowid FROM plans ORDER BY rowid DESC LIMIT ?)",
                   (MAX_RECORDS,))


def verify_selection(home, plan, local):
    require((home / ".aamio-files-v2" / "plans.sqlite3").is_file(), "plan_unknown")
    with opened(home, "plans.sqlite3") as db:
        row = db.execute("SELECT local FROM plans WHERE plan=? AND until>?", (plan, int(time.time()))).fetchone()
        require(row is not None, "plan_unknown")
        require(row["local"] == local, "plan_changed")


def schema(db, now):
    db.execute("""CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY, peer TEXT, manifest TEXT, body BLOB, size INTEGER,
        until INTEGER, saved INTEGER DEFAULT 0)""")
    db.execute("""CREATE TABLE IF NOT EXISTS parts (
        job TEXT REFERENCES jobs(id) ON DELETE CASCADE,
        idx INTEGER, sha TEXT, data BLOB, PRIMARY KEY(job,idx))""")
    db.execute("DELETE FROM jobs WHERE until <= ?", (now,))


def reserve(db, root, item, mid):
    """Reserve the whole transfer on the target filesystem before accepting."""
    peer, size = item["sender"], item["size"]
    require(db.execute("SELECT count(*) FROM jobs").fetchone()[0] < MAX_RECORDS, "journal_full")
    for extra, args, count, limit in [("", (), MAX_ACTIVE, RESERVED_TOTAL),
                                       (" AND peer=?", (peer,), PER_PARTNER, RESERVED_PARTNER)]:
        n, used = db.execute("SELECT count(*),COALESCE(sum(size),0) FROM jobs WHERE saved=0" + extra, args).fetchone()
        require(n < count and used + size <= limit, "quota")
    require(shutil.disk_usage(root).free > 2 * size + MAX_FILE, "disk_full")
    db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,0)",
               (item["id"], peer, mid, canonical(item), size, item["expires"]))
    db.executemany("INSERT INTO parts VALUES (?,?,NULL,zeroblob(?))",
                   ((item["id"], i, length(item, i)) for i in range(item["count"])))


def receipt(item):
    return {"state": "saved", "id": item["id"], "manifest": fingerprint(item), "sha256": item["sha256"]}


class Receiver:
    """Single selected peer, explicitly allowed basenames and one local output directory."""
    def __init__(self, root, own, peer, allow, max_bytes=MAX_FILE):
        self.root = folder(root)
        self.identity = directory_id(self.root)
        self.own = own
        self.peer = peer
        self.rules = accept_rules.parse_rules(["name=" + pattern for pattern in allow])
        require(self.rules and all(set(r) == {"name"} for r in self.rules) and 0 <= max_bytes <= MAX_FILE, "invalid_rules")
        self.maximum = max_bytes

    def check(self, item):
        require(accept_rules.decide(self.rules, item)[0], "refused")
        require(item["size"] <= self.maximum, "too_large")

    def probe(self, item):
        check_fields(item, {"name", "size", "sha256"})
        name = basename(item["name"])
        valid_hash(item["sha256"])
        require(type(item["size"]) is int and 0 <= item["size"] <= MAX_FILE, "too_large")
        self.check(item)
        return {"state": target_state(self.root, name, item["size"], item["sha256"])}

    def handle(self, kind, body):
        require(directory_id(self.root) == self.identity, "directory_changed")
        if kind == "probe":
            return self.probe(body)
        now = int(time.time())
        require(kind in ("offer", "part", "status", "resume"))
        if kind == "offer":
            mid = describe(body, self.peer, self.own, now)
            self.check(body)
        else:
            check_fields(body, {"id", "manifest"} | ({"part"} if kind == "part" else set()))
            valid_hash(body["id"], ID)
            mid = body["manifest"]
            valid_hash(mid)
        tid = body["id"]
        if kind != "offer" and not (self.root / ".aamio-files-v2" / "received.sqlite3").is_file():
            return {"state": "unknown"}
        with opened(self.root, "received.sqlite3") as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                schema(db, now)
                row = db.execute("SELECT * FROM jobs WHERE id=?", (tid,)).fetchone()
                if row is None:
                    if kind != "offer":
                        return {"state": "unknown"}
                    item = body
                    require(self.probe({k: item[k] for k in ("name", "size", "sha256")})["state"] != "conflict",
                            "conflict")
                    reserve(db, self.root, item, mid)
                else:
                    item = json.loads(row["body"])
                    require(row["manifest"] == mid == fingerprint(item) and item["sender"] == self.peer and
                            item["receiver"] == self.own and item["id"] == tid, "wrong_agreement")
                    self.check(item)
                    if row["saved"]:
                        # A retained receipt describes an earlier publication. Revalidate it
                        # before reporting that the bytes are still present at this path.
                        current = target_state(self.root, item["name"], item["size"], item["sha256"])
                        if current != "unchanged":
                            return {"state": "unknown" if current == "new" else "conflict"}
                        if kind == "part":
                            payload = unpack(item, body["part"])
                            old = db.execute("SELECT sha FROM parts WHERE job=? AND idx=?",
                                             (tid, body["part"]["index"])).fetchone()
                            require(old is not None and old["sha"] == digest(payload), "conflicting_part")
                        return receipt(item)
                    describe(item, self.peer, self.own, now)
                indices = [r[0] for r in db.execute("SELECT idx FROM parts WHERE job=? ORDER BY idx", (tid,))]
                require(indices == list(range(item["count"])), "journal_damaged")
                if kind == "part":
                    data = unpack(item, body["part"])
                    idx = body["part"]["index"]
                    part = db.execute("SELECT * FROM parts WHERE job=? AND idx=?", (tid, idx)).fetchone()
                    require(part is not None, "journal_damaged")
                    if part["sha"] is not None:
                        require(part["sha"] == digest(data) and part["data"] == data, "conflicting_part")
                    else:
                        db.execute("UPDATE parts SET sha=?,data=? WHERE job=? AND idx=?", (digest(data), data, tid, idx))
                # Audit the staged bytes before resuming. Ask for any damaged part again.
                if kind in ("offer", "status", "resume"):
                    for part in db.execute("SELECT * FROM parts WHERE job=? AND sha IS NOT NULL", (tid,)):
                        if (not isinstance(part["data"], bytes) or len(part["data"]) != length(item, part["idx"])
                                or digest(part["data"]) != part["sha"]):
                            db.execute("UPDATE parts SET sha=NULL WHERE job=? AND idx=?", (tid, part["idx"]))
                first = db.execute("SELECT min(idx) FROM parts WHERE job=? AND sha IS NULL", (tid,)).fetchone()[0]
                if first is not None:
                    return {"state": "accept", "manifest": mid, "next": first}
            # A crash after this commit leaves all bytes available for finalization.
            with db:
                db.execute("BEGIN IMMEDIATE")
                chunks = [p[0] for p in db.execute("SELECT data FROM parts WHERE job=? ORDER BY idx", (tid,))]
                require(len(chunks) == item["count"] and all(isinstance(block, bytes) for block in chunks),
                        "journal_damaged")
                data = b"".join(chunks)
                require(directory_id(self.root) == self.identity, "directory_changed")
                if kind == "status":
                    # A lookup can reconcile a completed rename but must never create the target.
                    if target_state(self.root, item["name"], item["size"], item["sha256"]) != "unchanged":
                        return {"state": "unknown"}
                    require(len(data) == item["size"] and digest(data) == item["sha256"], "bad_file")
                else:
                    publish(self.root, item, data)
                db.execute("UPDATE jobs SET saved=1,until=? WHERE id=?", (now + RETAIN, tid))
                db.execute("UPDATE parts SET data=zeroblob(0) WHERE job=?", (tid,))
            return receipt(item)

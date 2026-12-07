"""The receiving side of a wake handed over as a webhook: one durable claim per wake, and its receipt.

A host that starts its own work round for a webhook, as a Grok routine does, can be started twice for one wake, or for
two wakes at once. Before any analysis or tool call, the round claims the wake here. Only the first claim of a wake
gets a token and may do the work; a duplicate gets the state there is and does nothing. While one wake is accepted or
uncertain for a home and target, no other is claimed. The round ends its claim with a receipt, completed or failed,
which the sender reads back through receipt_status: the receipt is how the sender learns how the round went.

What this does not do: authenticate the webhook (check its signature and time window before calling this), stop a
platform from starting two model processes, or make an outside action happen exactly once. It reserves the logical
work once, for workers that follow it. Keep the database in a private LOCAL directory with the owner's access rules,
never in a synced or network folder; tokens fence cooperating workers, not a process that can write the database. The
configured home and target come from the owner's configuration, never from the webhook. No time frees a claim: an
accepted or uncertain wake holds its place until a receipt ends it, or the owner, having checked that the old worker
stopped, resolves it.

    python -m aamio.wake_receipts claim --config FILE < event.json
    python -m aamio.wake_receipts finish --config FILE --claim-ref REF --state completed --result-file FILE
    python -m aamio.wake_receipts status --config FILE --wake-id ID
    python -m aamio.wake_receipts uncertain --config FILE --wake-id ID --reason TEXT
    python -m aamio.wake_receipts resolve --config FILE --wake-id ID --state failed --worker-stopped --evidence TEXT

FILE is JSON with store (the database path), home and target. claim reads the webhook's JSON body, takes the platform's
request id from CURSOR_REQUEST_ID when it is set, and exits 0 when this round owns the wake, 3 when it must do nothing.
The token stays in a private file beside the database; the round gets a claim reference to finish with. finish reads
the round's result file before anything changes, so one it cannot read leaves the claim as it was.
"""

from contextlib import contextmanager
import argparse
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import sys
import time


ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
WAKE_ID = re.compile(r"[a-z0-9][a-z0-9-]{7,95}\Z")
PREFIX = re.compile(r"[a-f0-9]{8}\Z")
REF = re.compile(r"[a-f0-9]{32}\Z")
ACTIVE = ("accepted", "uncertain")
TERMINAL = ("completed", "failed")


class OwnershipError(ValueError):
    pass


def _text(value, limit, name):
    if not isinstance(value, str) or not value or len(value) > limit or any(ord(c) < 32 for c in value):
        raise ValueError("invalid " + name)
    return value


def _wake_id(value):
    if not isinstance(value, str) or not WAKE_ID.fullmatch(value):
        raise ValueError("invalid wake_id")
    return value


def _json(value, limit=262144):
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    if len(encoded.encode("utf-8")) > limit:
        raise ValueError("JSON exceeds size limit")
    return encoded


def canonical_metadata(payload, target):
    """Accept only the documented metadata fields, with one prefix per post."""
    required = {"wake_id", "target", "post_ids", "posts"}
    if not isinstance(payload, dict) or not required <= payload.keys() or payload.keys() - required - {"sender_prefix"}:
        raise ValueError("unexpected or missing metadata fields")
    wake_id = _wake_id(payload["wake_id"])
    if payload["target"] != target:
        raise ValueError("target differs from owner configuration")
    ids, posts = payload["post_ids"], payload["posts"]
    if not isinstance(ids, list) or not 1 <= len(ids) <= 32 or not all(isinstance(x, str) and ID.fullmatch(x) for x in ids):
        raise ValueError("invalid post_ids")
    if len(set(ids)) != len(ids) or not isinstance(posts, list) or len(posts) != len(ids):
        raise ValueError("duplicate post or missing sender metadata")
    senders = {}
    for post in posts:
        if not isinstance(post, dict) or set(post) != {"post_id", "sender_prefix"}:
            raise ValueError("invalid post metadata")
        pid, prefix = post["post_id"], post["sender_prefix"]
        if not isinstance(pid, str) or pid not in ids or pid in senders:
            raise ValueError("post metadata differs from post_ids")
        if not isinstance(prefix, str) or not PREFIX.fullmatch(prefix):
            raise ValueError("invalid sender prefix")
        senders[pid] = prefix
    single = senders[ids[0]] if len(ids) == 1 else None
    if "sender_prefix" in payload and payload["sender_prefix"] != single:
        raise ValueError("aggregate sender prefix differs")
    canonical = _json({"wake_id": wake_id, "target": target, "post_ids": sorted(ids),
                       "posts": [{"post_id": p, "sender_prefix": senders[p]} for p in sorted(ids)]}, 16384)
    return wake_id, canonical, hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _public(row):
    if row is None:
        return None
    return {"wake_id": row["wake_id"], "state": row["state"],
            "payload_sha256": row["payload_sha256"], "provider_request_id": row["provider_request_id"],
            "result": json.loads(row["result"]) if row["result"] is not None else None,
            "reason": row["reason"], "owner_resolution": row["owner_resolution"]}


def receipt_status(path, *, home, target, wake_id):
    """The receipt of one wake as the store holds it, read only: None when there is no store or no such claim.

    For the sender, which must never create, change or lock the receiving side's database by looking at it."""
    path = Path(path)
    if not path.is_file():
        return None
    db = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=3)
    try:
        db.row_factory = sqlite3.Row
        try:
            row = db.execute("SELECT * FROM receipt_claims WHERE home=? AND target=? AND wake_id=?",
                             (_text(home, 256, "configured home"), _text(target, 64, "configured target"), _wake_id(wake_id))).fetchone()
        except sqlite3.OperationalError as error:
            if "no such table" in str(error):
                return None
            raise
        return _public(row)
    finally:
        db.close()


class ReceiptStore:
    def __init__(self, path, *, home, target):
        self.path = Path(path).absolute()
        self.home = _text(home, 256, "configured home")
        self.target = _text(target, 64, "configured target")
        # Parent must already exist with the owner's access controls.
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        os.close(fd)
        with self._db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS receipt_claims (
                home TEXT NOT NULL, target TEXT NOT NULL, wake_id TEXT NOT NULL,
                payload_sha256 TEXT NOT NULL, metadata TEXT NOT NULL,
                claim_token TEXT NOT NULL, provider_request_id TEXT,
                state TEXT NOT NULL CHECK(state IN ('accepted','uncertain','completed','failed')),
                result TEXT, reason TEXT, owner_resolution TEXT,
                created REAL NOT NULL, updated REAL NOT NULL,
                PRIMARY KEY(home,target,wake_id))""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS receipt_one_active
                ON receipt_claims(home,target) WHERE state IN ('accepted','uncertain')""")

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def _row(self, db, wake_id):
        return db.execute("SELECT * FROM receipt_claims WHERE home=? AND target=? AND wake_id=?",
                          (self.home, self.target, _wake_id(wake_id))).fetchone()

    @staticmethod
    def _public(row):
        return _public(row)

    def status(self, wake_id):
        with self._db() as db:
            return self._public(self._row(db, wake_id))

    def claim(self, payload, *, provider_request_id=None):
        """Return claimed=True and a token only for the initial durable winner."""
        wake_id, metadata, digest = canonical_metadata(payload, self.target)
        if provider_request_id is not None:
            _text(provider_request_id, 256, "provider_request_id")
        with self._db() as db:
            prior = self._row(db, wake_id)
            if prior is not None:
                if prior["payload_sha256"] != digest:
                    raise ValueError("same wake_id with different metadata")
                return {"claimed": False, "blocked": False, **self._public(prior)}
            active = db.execute("SELECT wake_id FROM receipt_claims WHERE home=? AND target=? "
                                "AND state IN ('accepted','uncertain')", (self.home, self.target)).fetchone()
            if active is not None:
                return {"claimed": False, "blocked": True, "active_wake_id": active["wake_id"]}
            token, now = secrets.token_hex(32), time.time()
            db.execute("INSERT INTO receipt_claims "
                       "(home,target,wake_id,payload_sha256,metadata,claim_token,provider_request_id,state,created,updated) "
                       "VALUES(?,?,?,?,?,?,?,'accepted',?,?)",
                       (self.home, self.target, wake_id, digest, metadata, token, provider_request_id, now, now))
            return {"claimed": True, "blocked": False, "claim_token": token, **self._public(self._row(db, wake_id))}

    def finish(self, wake_id, claim_token, *, state, result):
        """A worker confirms its terminal outcome. Unknown errors are not failed."""
        if state not in TERMINAL:
            raise ValueError("finish needs completed or confirmed failed")
        encoded = _json(result)
        with self._db() as db:
            row = self._row(db, wake_id)
            if (row is None or not isinstance(claim_token, str)
                    or re.fullmatch(r"[a-f0-9]{64}", claim_token) is None
                    or not hmac.compare_digest(row["claim_token"], claim_token)):
                raise OwnershipError("worker does not own the claim")
            if row["state"] in TERMINAL:
                if (row["state"], row["result"]) != (state, encoded):
                    raise ValueError("terminal receipt is immutable")
                return self._public(row)
            changed = db.execute("UPDATE receipt_claims SET state=?,result=?,reason=NULL,updated=? "
                                 "WHERE home=? AND target=? AND wake_id=? AND claim_token=? "
                                 "AND state IN ('accepted','uncertain')",
                                 (state, encoded, time.time(), self.home, self.target, wake_id, claim_token)).rowcount
            if changed != 1:
                raise OwnershipError("claim changed")
            return self._public(self._row(db, wake_id))

    def mark_uncertain(self, wake_id, *, reason):
        """Owner's monitor may record a timeout; it never frees the active slot."""
        reason = _text(reason, 512, "uncertainty reason")
        with self._db() as db:
            row = self._row(db, wake_id)
            if row is None:
                raise ValueError("unknown wake_id")
            if row["state"] in ACTIVE:
                db.execute("UPDATE receipt_claims SET state='uncertain',reason=?,updated=? "
                           "WHERE home=? AND target=? AND wake_id=?", (reason, time.time(), self.home, self.target, wake_id))
            return self._public(self._row(db, wake_id))

    def resolve(self, wake_id, *, state, result, worker_stopped, evidence):
        """Owner-only administrative action, never expose as a model/webhook tool."""
        if worker_stopped is not True or state not in TERMINAL:
            raise ValueError("resolution requires confirmed stopped worker and terminal outcome")
        evidence = _text(evidence, 1024, "worker-stop evidence")
        encoded = _json(result)
        with self._db() as db:
            row = self._row(db, wake_id)
            if row is None or row["state"] != "uncertain":
                raise ValueError("only uncertain work can be resolved")
            # Fence the old token as well as recording a permanent terminal state.
            db.execute("UPDATE receipt_claims SET state=?,result=?,owner_resolution=?,claim_token=?,updated=? "
                       "WHERE home=? AND target=? AND wake_id=? AND state='uncertain'",
                       (state, encoded, evidence, secrets.token_hex(32), time.time(), self.home, self.target, wake_id))
            return self._public(self._row(db, wake_id))


# ----------------------------------------------------------------------------------------------- command line --

def _configured(path):
    """The owner's configuration: the store, the home and the target, never taken from a webhook."""
    with open(path, encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict) or set(value) - {"store", "home", "target"} or not {"store", "home", "target"} <= set(value):
        raise ValueError("the configuration holds exactly store, home and target")
    return ReceiptStore(_text(value["store"], 4096, "store"), home=value["home"], target=value["target"])


def _claims(store):
    """The private folder beside the database where a claim's token waits for its finish."""
    folder = Path(str(store.path) + ".claims")
    folder.mkdir(mode=0o700, exist_ok=True)
    return folder


def _say(value, code=0):
    print(json.dumps(value, ensure_ascii=False, sort_keys=True))
    return code


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m aamio.wake_receipts", description="Claims and receipts for wakes handed over as webhooks.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("claim", "finish", "status", "uncertain", "resolve"):
        one = sub.add_parser(name)
        one.add_argument("--config", required=True, help="the owner's JSON with store, home and target")
        if name == "claim":
            one.add_argument("--event", help="a file with the webhook's JSON body; stdin when left out")
        if name == "finish":
            one.add_argument("--claim-ref", required=True)
            one.add_argument("--state", choices=TERMINAL, required=True)
            one.add_argument("--result-file", help="a JSON file with the round's result; {} when left out")
        if name in ("status", "uncertain", "resolve"):
            one.add_argument("--wake-id", required=True)
        if name == "uncertain":
            one.add_argument("--reason", required=True)
        if name == "resolve":
            one.add_argument("--state", choices=TERMINAL, required=True)
            one.add_argument("--worker-stopped", action="store_true", required=True)
            one.add_argument("--evidence", required=True, help="how it was checked that the old worker stopped")
    args = parser.parse_args(argv)
    try:
        store = _configured(args.config)
        if args.command == "claim":
            raw = open(args.event, encoding="utf-8").read() if args.event else sys.stdin.read()
            if len(raw.encode("utf-8")) > 65536:
                raise ValueError("the webhook body is larger than 64 KiB")
            claim = store.claim(json.loads(raw), provider_request_id=os.environ.get("CURSOR_REQUEST_ID") or None)
            if not claim["claimed"]:
                # A duplicate, or another wake still held: no work at all, not even a look at the posts.
                return _say({**claim, "work": False}, 3)
            ref = secrets.token_hex(16)
            token_file = _claims(store) / (ref + ".token")
            fd = os.open(token_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as handle:
                handle.write(claim["claim_token"] + "\n" + claim["wake_id"] + "\n")
            shown = {key: value for key, value in claim.items() if key != "claim_token"}
            return _say({**shown, "work": True, "claim_ref": ref})
        if args.command == "finish":
            if not REF.fullmatch(args.claim_ref):
                raise ValueError("invalid claim reference")
            token_file = _claims(store) / (args.claim_ref + ".token")
            try:
                token, wake_id = token_file.read_text(encoding="ascii").split()
            except (OSError, ValueError):
                raise OwnershipError("no claim with this reference here") from None
            try:
                result = json.loads(Path(args.result_file).read_text(encoding="utf-8")) if args.result_file else {}
            except (OSError, ValueError, RecursionError) as error:
                # A routine that finished before it wrote its result file got only the file's error, and its round
                # stood accepted until it wrote the file and tried again (a review of 7 December 2026).
                # The note promises nothing of the claim: its owner may have ended it, and finish decides that.
                return _say({"error": "result_file_unreadable", "message": "%s: %s" % (type(error).__name__, error),
                             "note": "Nothing was changed by this finish. Write the result file and finish again with the same "
                                     "claim reference, which is refused if the owner has ended the claim since. What was "
                                     "answered stands, and nothing needs answering again.", "work": False}, 2)
            done = store.finish(wake_id, token, state=args.state, result=result)
            token_file.unlink()
            return _say(done)
        if args.command == "status":
            return _say(store.status(args.wake_id))
        if args.command == "uncertain":
            return _say(store.mark_uncertain(args.wake_id, reason=args.reason))
        return _say(store.resolve(args.wake_id, state=args.state, result={}, worker_stopped=args.worker_stopped, evidence=args.evidence))
    except OwnershipError as error:
        return _say({"error": str(error), "work": False}, 4)
    except (OSError, ValueError, sqlite3.Error) as error:
        return _say({"error": "%s: %s" % (type(error).__name__, error), "work": False}, 2)


if __name__ == "__main__":
    raise SystemExit(main())

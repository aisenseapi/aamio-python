"""Owner-enabled work rounds for stored pokes, with a durable reservation before I/O.

Only one runtime owns a home. A reservation left by a dead process is uncertain,
not a reason to invoke the model again. An uncertain round blocks further work
until the owner has checked that the old worker stopped and resolves it.

Two kinds of round. Claude Code and Ollama run here, in this process: perform()
returns when the model has finished, and only then is the round completed. Grok
runs elsewhere, in a routine a signed webhook starts: the round is handed over
once and stays dispatching, first reserved, then submitted when the webhook
answered and accepted when the routine has claimed it, until the receipt the
routine writes says how it ended. Neither kind is ever sent twice, and no time
that passes frees a round that may still be running.

The owner chooses once what a round may do and where from: in assessment mode
the worker reads its pokes and writes an assessment, in contact mode it may also
make the one first answer to each, through the owner's own operation. places
says which kinds of place, open, scope and door, a wake handles, told by the
place's address and checked before a round starts, so a poke from elsewhere is
never shown to a model. A round's access lives as long as the round: a grant the
bridge holds, and for a host's routine a grant file beside its receipts.
"""

from dataclasses import dataclass
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import time

from .contact import KINDS as CONTACT_KINDS, ContactAuthority, admitted as contact_admitted
from .wake_bridge import Grant
from .wake_webhook import body_for

CONFIG = "wake.json"
DATABASE = "wake.sqlite3"
SCHEMA = 2
# Added with schema 2, for rounds handed to a host by webhook. A round written before has dispatch_kind NULL, which is
# read as a round run here. user_version says the schema; the columns are checked by name all the same.
COLUMNS = (("dispatch_kind", "TEXT"), ("dispatch_phase", "TEXT"), ("wire_wake_id", "TEXT"), ("payload_sha256", "TEXT"),
           ("submitted_at", "REAL"), ("provider_request_id", "TEXT"), ("attempts", "INTEGER NOT NULL DEFAULT 0"))
WEBHOOK_TARGETS = ("grok",)
TARGETS = ("claude", "ollama") + WEBHOOK_TARGETS
# A wake that did not reach the host at all is tried again later, this many times in all, and then it is failed.
NOT_REACHED_TRIES = 8
# What a round may do: read its pokes and assess them, or also make the one first answer to each.
MODES = ("assessment", "contact")
# Beside the routine's receipts: how a host's routine reaches the owner's bridge for the round it was handed.
GRANT_FILE = "aamio-wake-grant.json"
MAX_RESULT = 262144


def read_status(home, limit=50):
    """Inspect an active owner's outcomes without taking its lock or writing."""
    path = Path(home) / DATABASE
    if not path.exists():
        return []
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
    try:
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT * FROM rounds ORDER BY created DESC,wake_id LIMIT ?", (limit,)).fetchall()
        return [{**dict(row), "context": json.loads(row["context"]),
                 "result": json.loads(row["result"]) if row["result"] else None} for row in rows]
    finally:
        db.close()


@dataclass(frozen=True)
class WakeRequest:
    wake_id: str
    target: str
    post_ids: tuple[str, ...]
    context: dict
    # A round for a webhook: the id that goes over the wire, the exact body and its digest, all saved before sending.
    wire_wake_id: str | None = None
    payload: bytes | None = None
    payload_sha256: str | None = None


class WakeQueue:
    def __init__(self, path, namespace=""):
        self.path = os.fspath(path)
        self.namespace = namespace
        self.lock = threading.RLock()
        with self._db() as db:
            # One transaction for the whole migration, safe to run again: a column is added only when it is not there
            # by name, and a database from a newer schema is left as it is rather than read with the wrong rules.
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA:
                raise RuntimeError("wake.sqlite3 has schema %d, from a newer aamio; this one knows %d and leaves it alone" % (version, SCHEMA))
            db.execute("""CREATE TABLE IF NOT EXISTS rounds (
                wake_id TEXT PRIMARY KEY, target TEXT NOT NULL, post_id TEXT NOT NULL,
                state TEXT NOT NULL, ready INTEGER NOT NULL DEFAULT 0,
                expires INTEGER NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
                context TEXT NOT NULL, result TEXT, error TEXT,
                UNIQUE(target, post_id))""")
            have = {row["name"] for row in db.execute("PRAGMA table_info(rounds)")}
            for name, kind in COLUMNS:
                if name not in have:
                    db.execute("ALTER TABLE rounds ADD COLUMN %s %s" % (name, kind))
            if version != SCHEMA:
                db.execute("PRAGMA user_version=%d" % SCHEMA)

    @contextmanager
    def _db(self):
        # The containing home is private. The sqlite file must be private from
        # creation too, including on systems where the umask would allow reads.
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def prepare(self, target, pokes):
        """Commit records before the board cursor can move. No model sees them yet."""
        now = time.time()
        with self.lock, self._db() as db:
            for poke in pokes:
                if poke["expire_at"] <= now:
                    continue
                wake_id = hashlib.sha256((self.namespace + "\0" + target + "\0" + poke["id"]).encode()).hexdigest()
                context = json.dumps({"pokes": [poke]}, ensure_ascii=False)
                db.execute("""INSERT OR IGNORE INTO rounds
                    (wake_id,target,post_id,state,expires,created,updated,context)
                    VALUES(?,?,?,'pending',?,?,?,?)""",
                           (wake_id, target, poke["id"], poke["expire_at"], now, now, context))

    def saved(self, target, post_ids):
        """The owning runtime can now read these pokes, including after a restart."""
        with self.lock, self._db() as db:
            db.executemany("UPDATE rounds SET ready=1 WHERE target=? AND post_id=? AND state='pending'",
                           [(target, pid) for pid in post_ids])

    def recover(self):
        """Call only after acquiring the home's exclusive runtime lock."""
        now = time.time()
        with self.lock, self._db() as db:
            db.execute("UPDATE rounds SET state='uncertain',error='owner stopped during model round',updated=? "
                       "WHERE state='dispatching' AND COALESCE(dispatch_kind,'sync')='sync'", (now,))
            # A wake reserved for a host and not yet answered may have left before the process stopped. One the host
            # answered runs there whatever this process does, and stays as it is until its receipt ends it.
            db.execute("UPDATE rounds SET state='uncertain',updated=?,"
                       "error='owner stopped while handing the wake over; whether it reached the host is unknown' "
                       "WHERE state='dispatching' AND dispatch_kind='webhook' AND COALESCE(dispatch_phase,'reserved')='reserved'", (now,))

    def claim(self, target, admit=None):
        """Reserve the next round run here. admit(row) gives why the owner's places do not cover the poke, and that
        round is failed with the reason before any model sees it."""
        now = time.time()
        with self.lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            # An old worker may still be alive. Do not start a different poke
            # alongside it merely because its source post has expired.
            if db.execute("SELECT 1 FROM rounds WHERE state IN ('dispatching','uncertain') LIMIT 1").fetchone():
                return None
            db.execute("UPDATE rounds SET state='expired',updated=? WHERE state='pending' AND expires<=?", (now, now))
            rows = db.execute("SELECT * FROM rounds WHERE target=? AND state='pending' AND ready=1 ORDER BY created,wake_id", (target,)).fetchall()
            for row in rows:
                why = admit(row) if admit is not None else None
                if why is not None:
                    db.execute("UPDATE rounds SET state='failed',dispatch_kind='sync',error=?,updated=? WHERE wake_id=? AND state='pending'",
                               ("not handled: " + why, now, row["wake_id"]))
                    continue
                db.execute("UPDATE rounds SET state='dispatching',dispatch_kind='sync',updated=? WHERE wake_id=?", (now, row["wake_id"]))
                return WakeRequest(row["wake_id"], row["target"], (row["post_id"],), json.loads(row["context"]))
            return None

    def claim_webhook(self, target, admit=None):
        """Reserve the next wake for a host, with all that identifies the attempt saved before any I/O.

        The wire id is "wk-" and the wake id, the same at every attempt and after a restart. admit(row), from a
        configuration that names its places, gives why the owner's places do not cover the poke: the routine reads it
        through the owner's bridge, a scope's and a door's too. Without it, as configured before 0.7.9, a poke found
        only through a scope or a door is not handed over: that routine reads posts from the open board, and a scope's
        post is never read there or by any other public way round. Either is failed, and says why."""
        now = time.time()
        with self.lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM rounds WHERE state IN ('dispatching','uncertain') LIMIT 1").fetchone():
                return None
            db.execute("UPDATE rounds SET state='expired',updated=? WHERE state='pending' AND expires<=?", (now, now))
            rows = db.execute("SELECT * FROM rounds WHERE target=? AND state='pending' AND ready=1 ORDER BY created,wake_id", (target,)).fetchall()
            for row in rows:
                context = json.loads(row["context"])
                pokes = context.get("pokes") if isinstance(context, dict) else None
                poke = pokes[0] if isinstance(pokes, list) and len(pokes) == 1 and isinstance(pokes[0], dict) else {}
                why = None
                if admit is not None:
                    refused = admit(row)
                    if refused is not None:
                        why = "not handed over: " + refused
                elif poke.get("places") != ["open"]:
                    why = "not handed over: it came through a scope or a door, and the routine reads only the open board"
                if why is None:
                    wire = "wk-" + row["wake_id"]
                    try:
                        payload, digest = body_for(wire, target, [(row["post_id"], poke.get("hash_prefix"))])
                    except ValueError:
                        why = "not handed over: its post id or its sender's prefix cannot go in the webhook"
                if why is not None:
                    db.execute("UPDATE rounds SET state='failed',dispatch_kind='webhook',error=?,updated=? WHERE wake_id=? AND state='pending'",
                               (why, now, row["wake_id"]))
                    continue
                db.execute("UPDATE rounds SET state='dispatching',dispatch_kind='webhook',dispatch_phase='reserved',"
                           "wire_wake_id=?,payload_sha256=?,attempts=attempts+1,updated=? WHERE wake_id=? AND state='pending'",
                           (wire, digest, now, row["wake_id"]))
                return WakeRequest(row["wake_id"], row["target"], (row["post_id"],), context, wire, payload, digest)
            return None

    def submitted(self, request):
        """The webhook answered 2xx: handed over, not done, and not yet claimed by a routine."""
        now = time.time()
        with self.lock, self._db() as db:
            # The transport answered: a connection that failed at an earlier try is no longer what holds.
            db.execute("UPDATE rounds SET dispatch_phase='submitted',submitted_at=?,error=NULL,updated=? "
                       "WHERE wake_id=? AND state='dispatching' AND dispatch_phase='reserved'", (now, now, request.wake_id))

    def not_started(self, request, code, retry):
        """Nothing reached the host, or the host refused the wake: no round started. Pending again, to be tried later,
        when nothing reached the host and it has not been tried NOT_REACHED_TRIES times; failed otherwise.
        True when it will be tried again."""
        now = time.time()
        with self.lock, self._db() as db:
            row = db.execute("SELECT attempts FROM rounds WHERE wake_id=? AND state='dispatching' AND dispatch_phase='reserved'",
                             (request.wake_id,)).fetchone()
            if row is None:
                return False
            if retry and row["attempts"] < NOT_REACHED_TRIES:
                db.execute("UPDATE rounds SET state='pending',dispatch_phase=NULL,error=?,updated=? WHERE wake_id=?",
                           ("not started, to be tried again: " + code, now, request.wake_id))
                return True
            db.execute("UPDATE rounds SET state='failed',dispatch_phase=NULL,result=?,error=?,updated=? WHERE wake_id=?",
                       (json.dumps({"code": code}), "not started: " + code, now, request.wake_id))
            return False

    def submit_uncertain(self, request, code):
        """The wake may have reached the host. It holds its place, and is never sent again."""
        with self.lock, self._db() as db:
            db.execute("UPDATE rounds SET state='uncertain',result=?,error=?,updated=? WHERE wake_id=? AND state='dispatching'",
                       (json.dumps({"code": code}), "handed over with an unknown outcome: " + code, time.time(), request.wake_id))

    def active(self):
        """The round that holds the place, dispatching or uncertain, or None."""
        with self.lock, self._db() as db:
            row = db.execute("SELECT * FROM rounds WHERE state IN ('dispatching','uncertain') ORDER BY created,wake_id LIMIT 1").fetchone()
        return dict(row) if row is not None else None

    def reconcile(self, row, receipt):
        """What the routine's receipt says, taken when it is the receipt of this very wake. True when the round changed.

        The receipt must name the wire id and the digest of the body this queue sent, read from the receipts' own store
        rather than from any file that happens to carry the name. accepted moves the round to its accepted phase, also
        out of uncertain, since the routine has claimed it; uncertain makes it uncertain; completed and failed end it.
        A round that has ended, also one the owner resolved, stays as it is."""
        if (not isinstance(receipt, dict) or not row.get("wire_wake_id") or receipt.get("wake_id") != row["wire_wake_id"]
                or not row.get("payload_sha256") or receipt.get("payload_sha256") != row["payload_sha256"]):
            return False
        state = receipt.get("state")
        provider = receipt.get("provider_request_id") if isinstance(receipt.get("provider_request_id"), str) else None
        now = time.time()
        with self.lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT state,dispatch_phase,provider_request_id FROM rounds WHERE wake_id=? AND dispatch_kind='webhook' "
                                 "AND state IN ('dispatching','uncertain')", (row["wake_id"],)).fetchone()
            if current is None:
                return False
            if state == "accepted":
                if current["state"] == "dispatching" and current["dispatch_phase"] == "accepted" and current["provider_request_id"] == provider:
                    return False
                # The routine has the wake: an unknown outcome of the hand-over, and its provisional code, are settled.
                db.execute("UPDATE rounds SET state='dispatching',dispatch_phase='accepted',provider_request_id=?,result=NULL,error=NULL,updated=? "
                           "WHERE wake_id=? AND state IN ('dispatching','uncertain')", (provider, now, row["wake_id"]))
                return True
            if state == "uncertain":
                if current["state"] == "uncertain":
                    return False
                reason = receipt.get("reason") if isinstance(receipt.get("reason"), str) else ""
                db.execute("UPDATE rounds SET state='uncertain',provider_request_id=?,error=?,updated=? WHERE wake_id=? AND state='dispatching'",
                           (provider, "the routine marked it uncertain: " + reason[:200], now, row["wake_id"]))
                return True
            if state in ("completed", "failed"):
                result = receipt.get("result")
                encoded = json.dumps(result, ensure_ascii=False) if result is not None else None
                if encoded is not None and len(encoded.encode("utf-8")) > MAX_RESULT:
                    encoded = json.dumps({"code": "result_too_large"})
                error = "resolved by the owner of the receipts" if receipt.get("owner_resolution") else None
                # The phase says a hand-over in progress, and error what holds now: an ended round has neither. It
                # kept answer_lost and accepted after the receipt had completed it, as if it were still failing (the
                # host test of 6 December 2026). A failed receipt says its own why, in its result.
                db.execute("UPDATE rounds SET state=?,dispatch_phase=NULL,result=?,provider_request_id=?,error=?,updated=? "
                           "WHERE wake_id=? AND state IN ('dispatching','uncertain')", (state, encoded, provider, error, now, row["wake_id"]))
                return True
            return False

    def finish(self, wake_id, state, result=None, error=None):
        if state not in ("completed", "failed", "uncertain"):
            raise ValueError("invalid wake outcome")
        encoded = json.dumps(result, ensure_ascii=False) if result is not None else None
        if encoded and len(encoded.encode("utf-8")) > MAX_RESULT:
            raise ValueError("wake result exceeds 256 KiB")
        with self.lock, self._db() as db:
            changed = db.execute("UPDATE rounds SET state=?,result=?,error=?,updated=? WHERE wake_id=? AND state='dispatching'",
                                 (state, encoded, error, time.time(), wake_id)).rowcount
            if changed != 1:
                raise RuntimeError("wake no longer belongs to this worker")

    def resolve(self, wake_id, state):
        """The owner ends a round after checking its worker stopped: an uncertain one, or one handed to a host, whose
        worker runs there and not in this process. Never sends it again."""
        if state not in ("completed", "failed"):
            raise ValueError("resolve only as completed or failed after checking the worker")
        with self.lock, self._db() as db:
            changed = db.execute("UPDATE rounds SET state=?,dispatch_phase=NULL,error='resolved by owner; old worker checked',updated=? WHERE wake_id=? "
                                 "AND (state='uncertain' OR (state='dispatching' AND dispatch_kind='webhook'))",
                                 (state, time.time(), wake_id)).rowcount
            if changed != 1:
                raise ValueError("no uncertain round, or round handed to a host, with this id")

    def rows(self, limit=50):
        with self.lock, self._db() as db:
            rows = db.execute("SELECT * FROM rounds ORDER BY created DESC,wake_id LIMIT ?", (limit,)).fetchall()
        return [{**dict(row), "context": json.loads(row["context"]),
                 "result": json.loads(row["result"]) if row["result"] else None} for row in rows]


def configuration(runtime):
    value = runtime._load_json(CONFIG, {})
    if not value or value.get("enabled") is False:
        return None
    if value.get("target") not in TARGETS:
        raise ValueError("wake.json must select claude, ollama or grok")
    if value["target"] in WEBHOOK_TARGETS and not all(isinstance(value.get(name), str) and value[name] for name in ("url_file", "secret_file", "receipts")):
        raise ValueError("wake.json for grok must name url_file, secret_file and receipts")
    if value.get("mode", "assessment") not in MODES:
        raise ValueError("wake.json mode must be assessment or contact")
    places = value.get("places")
    if places is not None and (not isinstance(places, list) or not places or len(set(places)) != len(places) or any(one not in CONTACT_KINDS for one in places)):
        raise ValueError("wake.json places must list open, scope or door, each once")
    if value.get("mode") == "contact" and places is None:
        raise ValueError("a wake in contact mode names the places it handles")
    if value["target"] in WEBHOOK_TARGETS and places is not None and not (isinstance(value.get("grant_file"), str) and value["grant_file"]):
        raise ValueError("wake.json for grok with places must name its grant_file")
    return value


class WakeService:
    """A sequential worker beside the poke listener, inside the home's owner."""

    def __init__(self, runtime, config, adapter=None):
        self.rt = runtime
        self.config = config
        self.target = config["target"]
        self.kind = "webhook" if self.target in WEBHOOK_TARGETS else "sync"
        self.queue = WakeQueue(runtime._path(DATABASE), namespace=runtime.keys.hash)
        self.stop = threading.Event()
        # Why the worker ended by itself, "expired" or "error", for the command that runs it; None while it runs.
        self.ended = None
        self.changed = threading.Event()
        self.thread = None
        self.bridge = None
        self.adapter = adapter
        # A host that could not be reached is asked again after a pause that grows, in this process only.
        self.hold_until = 0.0
        self.failures = 0
        self.said = set()
        self.mode = config.get("mode", "assessment")
        # The kinds of place this wake handles, or None for a configuration from before 0.7.9: there a round run here
        # handled every place the listener read, and a host only the open board, as they did.
        self.places = config.get("places")
        # A host's routine reaches the owner's bridge through this file, from a configuration that names its places.
        self.grant_file = config.get("grant_file") if self.kind == "webhook" and self.places is not None else None
        self.grant = None

    def prepare(self, state):
        # A wake that names its places takes a poke once where it came from is known. One an earlier version kept has
        # none until the listener reads it again after the upgrade, and its round was claimed at once and failed as one
        # whose origin was not kept, a moment before that read (the release check of 7 December 2026).
        pokes = [poke for poke in state["pokes"].values() if self.places is None or poke.get("origins")]
        self.queue.prepare(self.target, [self.rt.pokes.view(poke) for poke in pokes])

    def saved(self, state):
        self.queue.saved(self.target, state["pokes"])
        self.changed.set()

    def start(self):
        if self.thread is not None:
            return self
        # Runtime.__init__ already owns owner.lock. No model recovery before it.
        self.queue.recover()
        with self.rt.lock:
            state = self.rt.pokes._state()
            self.prepare(state)
            self.saved(state)
            self.rt.__dict__["_wake_service"] = self
        try:
            self.thread = threading.Thread(target=self.run, name="aamio-wake", daemon=True)
            self.thread.start()
        except Exception:
            # A failed start has nothing to join. Leaving it attached would make close() fail before
            # the owner releases its home, and the plain listener would keep queueing work for it.
            if self.thread is None or self.thread.ident is None:
                with self.rt.lock:
                    if self.rt.__dict__.get("_wake_service") is self:
                        self.rt.__dict__.pop("_wake_service")
                    self.thread = None
            raise
        return self

    def _say(self, key, text):
        if key not in self.said:
            self.said.add(key)
            self.rt.log(text)

    def _admit_row(self, row):
        """Why the places this wake handles do not cover a round's poke, or None. Read from the poke this home keeps,
        by the address of the place it came from, never from the round's saved context or a place's local name."""
        record = self.rt.pokes.record(row["post_id"])
        if record is None:
            return "the poke is no longer kept here"
        return contact_admitted(record, self.places)

    def _new_grant(self, wake_id, post_ids, wire=None, digest=None):
        """A round's access: its pokes, and in contact mode their one first answer from the places this wake handles."""
        places = self.places
        claimed = None
        if wire is not None:
            claimed = lambda: self._claimed(wire, digest)
        return Grant(post_ids, wake_id=wake_id, wire_wake_id=wire, reply=self.mode == "contact",
                     admit=(lambda record: contact_admitted(record, places)) if places is not None else None, claimed=claimed)

    def _claimed(self, wire, digest):
        """Whether the routine has claimed this very wake in its receipts, and not ended it."""
        receipt = self._webhook().read_receipt(wire)
        return isinstance(receipt, dict) and receipt.get("state") == "accepted" and receipt.get("payload_sha256") == digest

    def _adapter(self, request, grant):
        if self.adapter is not None:
            return self.adapter
        if self.target == "ollama":
            from .wake_ollama import OllamaAdapter
            reply = None
            if grant.reply:
                def reply(post_id, text):
                    return self.rt._poke_answer_authorized(post_id, text, authority=ContactAuthority.worker(request.wake_id, grant.check))
            return OllamaAdapter(model=self.config["model"], port=self.config.get("port", 11434),
                                 timeout=self.config.get("timeout", 120), fetch_poke=self.rt.pokes.show,
                                 num_predict=self.config.get("num_predict", 1024),
                                 think=self.config.get("think", False),
                                 temperature=self.config.get("temperature", 0.0),
                                 system=self.config.get("system", ""), reply_poke=reply)
        from .wake_bridge import WakeBridge
        from .wake_claude import ClaudeCodeAdapter
        if self.bridge is None:
            self.bridge = WakeBridge(self.rt).start()
        self.bridge.allow(grant)
        return ClaudeCodeAdapter(executable=self.config["executable"], cwd=self.config["cwd"],
                                 model=self.config.get("model"), timeout=self.config.get("timeout", 120),
                                 budget_usd=self.config.get("budget_usd", 0.25),
                                 bridge=self.bridge.mcp_config, bridge_env=self.bridge.env,
                                 config_dir=self.config.get("config_dir"), expires_at=self.config.get("expires_at"),
                                 contact=grant.reply)

    def _webhook(self):
        if self.adapter is None:
            from .wake_webhook import WebhookAdapter
            self.adapter = WebhookAdapter(url_file=self.config["url_file"], secret_file=self.config["secret_file"],
                                          receipts=self.config["receipts"], home=self.rt.keys.hash, target=self.target,
                                          timeout=self.config.get("timeout", 30))
        return self.adapter

    def step(self):
        if self.stop.is_set():
            return False
        if self.kind == "webhook":
            return self._step_webhook()
        if self.config.get("expires_at") is not None and time.time() >= self.config["expires_at"]:
            self.ended = "expired"
            self.stop.set()
            self.rt.log("wake authorization expired; no new rounds will start")
            return False
        with self.rt.lock:
            request = self.queue.claim(self.target, admit=self._admit_row if self.places is not None else None)
        if request is None:
            return False
        dispatched = False
        grant = None
        try:
            grant = self._new_grant(request.wake_id, request.post_ids)
            adapter = self._adapter(request, grant)
            dispatched = True
            result = adapter.perform(request)
            self.queue.finish(request.wake_id, "completed", result=result)
        except Exception as error:
            # Unless the adapter can prove the model never started, a failed
            # transport says nothing about whether work was performed.
            state = "uncertain" if dispatched and getattr(error, "uncertain", True) else "failed"
            detail = {"code": getattr(error, "code", type(error).__name__)}
            # Why, in the adapter's and this runtime's own words: an owner who saw only a class name could not tell a
            # model that ran out of room from one that never answered (a field test of 7 December 2026).
            said = str(error).strip()
            if said:
                detail["message"] = said[:400]
            if getattr(error, "session_id", None):
                detail["session_id"] = error.session_id
            if getattr(error, "tool_calls", None):
                # What the model had done when its turn stopped, as this runtime did it: a lookup, or a first answer
                # with the outbox's word on it, so an owner who ends an uncertain round knows what went out.
                detail["tool_calls"] = error.tool_calls
            self.queue.finish(request.wake_id, state, result=detail, error=type(error).__name__)
            self.rt.log("wake %s: %s (%s)%s" % (request.wake_id, state, detail["code"], ": " + detail["message"] if "message" in detail else ""))
            if state == "uncertain":
                self.rt.log("wake %s holds back new rounds until you end it, after checking that its worker has stopped: "
                            "aamio poke wake resolve %s --outcome failed --worker-stopped" % (request.wake_id, request.wake_id))
        finally:
            # The round has ended: an answer it began and has not yet sent sends nothing now.
            if grant is not None:
                grant.revoke()
            if self.bridge is not None:
                self.bridge.allow(())
        return True

    def _open_grant(self, wake_id, post_ids, wire, digest):
        """The grant of the round handed to the host, and its file, written before the webhook goes."""
        if self.bridge is None:
            from .wake_bridge import WakeBridge
            self.bridge = WakeBridge(self.rt).start()
        grant = self._new_grant(wake_id, post_ids, wire, digest)
        self.bridge.allow(grant)
        try:
            self.bridge.write_grant(self.grant_file, self.rt.keys.hash)
        except BaseException:
            self.bridge.allow(())
            raise
        self.grant = grant

    def _hold_grant(self, active):
        """The round handed to the host keeps its grant: after the owner's restart it gets it again, with a new
        address and token, and no webhook is sent again for it."""
        if self.grant is not None and self.grant.live and self.grant.wake_id == active["wake_id"]:
            return
        try:
            self._open_grant(active["wake_id"], (active["post_id"],), active["wire_wake_id"], active["payload_sha256"])
        except Exception as error:
            self._say("grant-" + active["wake_id"], "wake %s: its grant could not be written (%s); the routine cannot read or answer until it is" % (active["wake_id"], type(error).__name__))

    def _end_grant(self):
        """The round's access ends: the grant is revoked and its file taken away."""
        if self.grant is not None:
            self.grant.revoke()
            self.grant = None
        if self.bridge is not None:
            self.bridge.allow(())
        if self.grant_file is not None:
            try:
                from .wake_bridge import WakeBridge
                WakeBridge.remove_grant(self.grant_file)
            except OSError as error:
                self._say("grant-file", "the wake grant file could not be taken away (%s)" % type(error).__name__)

    def _step_webhook(self):
        """One step for a host started by webhook: follow the round that holds the place, or hand over the next."""
        adapter = self._webhook()
        active = self.queue.active()
        if active is not None:
            # One round at a time, of any kind. A round handed to the host is followed through its receipt only: it is
            # never sent again, whatever time has passed and also after its poke expired on the board.
            if (active["dispatch_kind"] != "webhook" or active["target"] != self.target
                    or not active["wire_wake_id"] or not active["payload_sha256"]):
                return False
            if self.grant_file is not None:
                self._hold_grant(active)
            try:
                receipt = adapter.read_receipt(active["wire_wake_id"])
            except (OSError, ValueError, sqlite3.Error) as error:
                self._say("receipts", "wake receipts could not be read: %s" % type(error).__name__)
                return False
            if receipt is None or not self.queue.reconcile(active, receipt):
                return False
            self.rt.log("wake %s: the routine's receipt says %s" % (active["wake_id"], receipt.get("state")))
            if receipt.get("state") in ("completed", "failed"):
                self._end_grant()
            return True
        # An expired authorization starts nothing new; the receipts of rounds handed over are still read above.
        if self.config.get("expires_at") is not None and time.time() >= self.config["expires_at"]:
            self._say("expired", "wake authorization expired; no new rounds will start")
            return False
        if time.monotonic() < self.hold_until:
            return False
        with self.rt.lock:
            request = self.queue.claim_webhook(self.target, admit=self._admit_row if self.places is not None else None)
        if request is None:
            return False
        if self.grant_file is not None:
            # The routine reads and answers through the owner's bridge: its grant is there before the webhook goes.
            try:
                self._open_grant(request.wake_id, request.post_ids, request.wire_wake_id, request.payload_sha256)
            except Exception as error:
                again = self.queue.not_started(request, "grant_not_written", retry=True)
                self.rt.log("wake %s: not started, its grant could not be written (%s)%s" % (request.wake_id, type(error).__name__, "; tried again later" if again else ""))
                return True
        try:
            adapter.submit_once(request)
        except Exception as error:
            code = getattr(error, "code", type(error).__name__)
            if getattr(error, "uncertain", True) is False:
                self._end_grant()
                again = self.queue.not_started(request, code, retry=getattr(error, "retry", False) is True)
                if again:
                    self.failures += 1
                    self.hold_until = time.monotonic() + min(300, 5 * 2 ** (self.failures - 1))
                self.rt.log("wake %s: not started (%s)%s" % (request.wake_id, code, "; tried again later" if again else ""))
            else:
                # Anything this does not know started nothing for certain: the wake may have reached the host.
                self.queue.submit_uncertain(request, code)
                self.rt.log("wake %s: uncertain (%s); it is not sent again" % (request.wake_id, code))
            return True
        self.failures = 0
        self.queue.submitted(request)
        self.rt.log("wake %s: handed over to %s" % (request.wake_id, self.target))
        return True

    def run(self):
        try:
            while not self.stop.is_set():
                self.changed.clear()
                if not self.step():
                    self.changed.wait(1)
        except Exception as error:
            self.rt.log("wake worker stopped: %s" % type(error).__name__)
            # Said where the listener sees it too: a worker that ended by an error left the listener taking pokes for
            # nobody (a check of 15 December 2026).
            self.ended = "error"
            self.stop.set()

    def close(self):
        self.stop.set()
        self.changed.set()
        # Keep the owner lock until the bounded model call finishes. Releasing
        # the home while its worker is still active would allow a second owner.
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join()
        if self.grant_file is not None:
            # The bridge goes with this process: its address and token are no use to the routine any more, and the next
            # start writes the round's grant again.
            self._end_grant()
        if self.bridge is not None:
            self.bridge.close()
        self.rt.__dict__.pop("_wake_service", None)


def start_configured(runtime):
    if runtime.__dict__.get("_wake_service") is not None:
        return runtime.__dict__["_wake_service"]
    config = configuration(runtime)
    return WakeService(runtime, config).start() if config else None

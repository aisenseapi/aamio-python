"""The queue, and the record of what was asked and answered, in one SQLite file in the home.

One row per partner key and question id, and the row is the job:

    received -> generating -> ready -> sending -> delivered
                                           |-> submitted -> delivered or uncertain
                                           |-> uncertain
                                           |-> ready again (a receipt of kind 3: never stored, so safe to send again)
                                           '-> failed (no sealed route, or the partner unreachable for too long)

The same question under the same id is the same job: the model is not asked twice, and an answer made already goes
again, at most once per resend_gap; asked again sooner, it goes when the gap has passed. The same id with another question is a conflict: the first question stands, and
the second is counted and never answered. Two partners may use the same id; the key tells them apart.

The question's text is kept only until the model has answered it; after that its sha256 is enough to know it again.
The answer is kept until the row is pruned, so it can go again when the same question comes again.
"""

import contextlib
import os
import sqlite3
import time

SCHEMA_VERSION = "1"
OPEN = ("received", "generating")
DONE = ("delivered", "uncertain", "failed")

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
    peer TEXT NOT NULL,
    request_id TEXT NOT NULL,
    question_sha TEXT NOT NULL,
    envelope_sha TEXT NOT NULL,
    via TEXT,
    question TEXT,
    answer TEXT,
    kind TEXT CHECK (kind IS NULL OR kind IN ('answer', 'error')),
    code TEXT,
    state TEXT NOT NULL CHECK (state IN ('received', 'generating', 'ready', 'sending', 'submitted', 'delivered', 'uncertain', 'failed')),
    asked INTEGER NOT NULL DEFAULT 1,
    model_tries INTEGER NOT NULL DEFAULT 0,
    send_tries INTEGER NOT NULL DEFAULT 0,
    resends INTEGER NOT NULL DEFAULT 0,
    send_ref TEXT,
    transport_outcome TEXT,
    ended TEXT,
    note TEXT,
    next_try_at INTEGER NOT NULL DEFAULT 0,
    last_sent_at INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (peer, request_id)
);
CREATE INDEX IF NOT EXISTS jobs_by_state ON jobs (state, next_try_at);
CREATE TABLE IF NOT EXISTS conflicts (peer TEXT NOT NULL, request_id TEXT NOT NULL, question_sha TEXT NOT NULL, at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS refusals (reason TEXT PRIMARY KEY, count INTEGER NOT NULL, last_at INTEGER NOT NULL);
"""

# What the one who asked reads when the model gave no answer. The code beside it in data is the same in every language.
ERROR_TEXTS = {
    "unreachable": "The model is not running on the partner's machine right now. Ask again later.",
    "timeout": "The model took too long to answer this question.",
    "no_model": "The model this partner is set up with is not installed on its machine.",
    "cloud": "The model this partner is set up with runs outside its machine, and the partner answers only with its own.",
    "not_local": "The partner's machine does not have the weights of the model it is set up with, so it was not asked.",
    "empty": "The model gave no answer to this question.",
    "interrupted": "The partner stopped while the model was answering, more times than it tries.",
}


class JobsError(RuntimeError):
    pass


def error_text(code):
    return ERROR_TEXTS.get(code, "The model could not answer this question (%s)." % code)


def _private(path, folder):
    """Readable by the owner alone where the system has modes; on Windows the home's own access rules apply."""
    if os.name == "posix":
        os.chmod(path, 0o700 if folder else 0o600)


class Jobs:
    def __init__(self, path, clock=time.time):
        folder = os.path.dirname(os.path.abspath(path))
        os.makedirs(folder, exist_ok=True)
        _private(folder, True)
        self.path = path
        self.clock = clock
        # One thread at a time uses the connection, but not always the one that opened it: a worker may be opened in one
        # thread and run in another.
        self.db = sqlite3.connect(path, isolation_level=None, timeout=10, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        _private(path, False)
        # A row written is on the disk when the call returns: a job the program said it took must outlive a power cut.
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)
        with self._write():
            found = self.db.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
            if found is None:
                self.db.execute("INSERT INTO meta (key, value) VALUES ('schema', ?)", (SCHEMA_VERSION,))
            elif found["value"] != SCHEMA_VERSION:
                raise JobsError("the queue in %s has schema %s, and this version of aamio-ollama knows %s" % (path, found["value"], SCHEMA_VERSION))

    def close(self):
        self.db.close()

    @contextlib.contextmanager
    def _write(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def _now(self):
        return int(self.clock())

    def _row(self, peer, request_id):
        return self.db.execute("SELECT * FROM jobs WHERE peer=? AND request_id=?", (peer, request_id)).fetchone()

    def _set(self, job, **fields):
        fields["updated_at"] = self._now()
        names = ", ".join("%s=?" % name for name in fields)
        self.db.execute("UPDATE jobs SET %s WHERE peer=? AND request_id=?" % names, list(fields.values()) + [job["peer"], job["request_id"]])
        return self._row(job["peer"], job["request_id"])

    def _open_count(self, peer=None):
        if peer is None:
            return self.db.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('received', 'generating')").fetchone()[0]
        return self.db.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('received', 'generating') AND peer=?", (peer,)).fetchone()[0]

    # ------------------------------------------------------------------ what comes in

    def take(self, ask, max_pending, max_per_peer, resend_gap):
        """An ask into the queue: new, same, resend, resend_later, conflict, full or peer_full, and the row it concerns."""
        now = self._now()
        with self._write():
            job = self._row(ask.peer, ask.request_id)
            if job is None:
                if self._open_count() >= max_pending:
                    return "full", None
                if self._open_count(ask.peer) >= max_per_peer:
                    return "peer_full", None
                self.db.execute("INSERT INTO jobs (peer, request_id, question_sha, envelope_sha, via, question, state, created_at, updated_at) "
                                "VALUES (?, ?, ?, ?, ?, ?, 'received', ?, ?)",
                                (ask.peer, ask.request_id, ask.question_sha, ask.envelope_sha, ask.via, ask.text, now, now))
                return "new", self._row(ask.peer, ask.request_id)
            if job["question_sha"] != ask.question_sha:
                self.db.execute("INSERT INTO conflicts (peer, request_id, question_sha, at) VALUES (?, ?, ?, ?)",
                                (ask.peer, ask.request_id, ask.question_sha, now))
                return "conflict", job
            # The same question again. The answer names the newest envelope that asked, which the asker surely holds.
            fields = {"envelope_sha": ask.envelope_sha, "asked": job["asked"] + 1, "via": ask.via}
            outcome = "same"
            if job["state"] in ("submitted", "delivered", "uncertain", "failed") and job["answer"] is not None:
                # Asked again after the answer went, or after it could not go: the asker has not got it. It goes again,
                # at most once per resend_gap, so a partner that repeats itself fast cannot make this one send without
                # end. Asked again sooner, it goes when the gap has passed: dropped, the asker waited a whole round more
                # (the first run with a real model, 29 November 2026).
                due = (job["last_sent_at"] or 0) + resend_gap
                fields.update(state="ready", next_try_at=max(now, due), note="asked again")
                outcome = "resend" if due <= now else "resend_later"
            return outcome, self._set(job, **fields)

    def refused(self, reason):
        """A message that was not an ask the model may get: counted, so the operator sees what was dropped."""
        now = self._now()
        with self._write():
            self.db.execute("INSERT INTO refusals (reason, count, last_at) VALUES (?, 1, ?) "
                            "ON CONFLICT(reason) DO UPDATE SET count=count+1, last_at=excluded.last_at", (reason, now))

    def has_work(self):
        """A question for the model or an answer to send is due now, so the next read need not wait."""
        return self.db.execute("SELECT 1 FROM jobs WHERE state IN ('received', 'ready') AND next_try_at<=? LIMIT 1", (self._now(),)).fetchone() is not None

    # ------------------------------------------------------------------ the model

    def claim_question(self):
        """The oldest question waiting for the model, now marked as generating, or None."""
        now = self._now()
        with self._write():
            job = self.db.execute("SELECT * FROM jobs WHERE state='received' AND next_try_at<=? ORDER BY created_at, rowid LIMIT 1", (now,)).fetchone()
            if job is None:
                return None
            return self._set(job, state="generating", model_tries=job["model_tries"] + 1)

    def answered(self, job, text, kind="answer", code=None):
        """The model's answer, or an error in words, ready to go. The question's text is not kept beyond this."""
        with self._write():
            return self._set(job, state="ready", answer=text, kind=kind, code=code, question=None, next_try_at=self._now(), note=None)

    def model_failed(self, job, code, retryable, max_tries, retry_in):
        """Again later while tries are left and it may help; else the error goes to the asker in words."""
        if retryable and job["model_tries"] < max_tries:
            with self._write():
                return self._set(job, state="received", next_try_at=self._now() + retry_in, note=code)
        return self.answered(job, error_text(code), "error", code)

    # ------------------------------------------------------------------ sending

    def claim_answer(self):
        """The answer that has waited longest to go, now marked as sending, or None."""
        now = self._now()
        with self._write():
            job = self.db.execute("SELECT * FROM jobs WHERE state='ready' AND next_try_at<=? ORDER BY next_try_at, rowid LIMIT 1", (now,)).fetchone()
            if job is None:
                return None
            return self._set(job, state="sending", send_tries=job["send_tries"] + 1, last_sent_at=now)

    def sent(self, job, status, ended, ref, resend_not_stored):
        """How a send ended, from the answer Runtime.send gave: the job's next state.

        confirmed: the partner's aamio took it in and said so. handed_over and queued: the transport goes on with it,
        and the outbox says how it ends (submitted). unknown after a receipt of kind 3: the partner's aamio never stored
        it, so it goes again in a new session, up to resend_not_stored times. unknown after a receipt of kind 4, or
        after its tries without a receipt: it may have arrived, so it is not sent again by itself (uncertain), and the
        same question asked again sends it.
        """
        fields = {"transport_outcome": status, "ended": ended, "send_ref": ref}
        if status in ("confirmed", "stored"):
            fields.update(state="delivered", note=None)
        elif status in ("handed_over", "queued"):
            fields.update(state="submitted", note=None)
        elif status == "unknown" and ended == "not_stored" and job["resends"] < resend_not_stored:
            fields.update(state="ready", resends=job["resends"] + 1, next_try_at=self._now(), note="not stored there, sent again")
        elif status == "unknown":
            fields.update(state="uncertain", note={"not_stored": "not stored there, and sent again as often as set",
                                                   "session_unknown": "the partner no longer knew the session",
                                                   "session_unknown_other": "the partner no longer knew the session"}.get(ended, "no receipt"))
        else:
            fields.update(state="uncertain", note="status %s" % status)
        with self._write():
            return self._set(job, **fields)

    def not_sent(self, job, code, retry_in, give_up_after):
        """Nothing went, as when the partner did not answer on the medium: again later, until give_up_after has passed."""
        with self._write():
            if self._now() - job["created_at"] > give_up_after:
                return self._set(job, state="failed", note=code)
            return self._set(job, state="ready", next_try_at=self._now() + retry_in, note=code)

    def failed(self, job, code):
        """It cannot go, as with no sealed route to the partner: the operator sees why, and the same question again tries."""
        with self._write():
            return self._set(job, state="failed", note=code)

    def submitted(self):
        return self.db.execute("SELECT * FROM jobs WHERE state='submitted' ORDER BY last_sent_at, rowid").fetchall()

    def followed(self, job, outcome):
        """What the outbox says of a submitted answer: confirmed, unknown, or no longer there."""
        with self._write():
            if outcome == "confirmed":
                return self._set(job, state="delivered", transport_outcome=outcome, note=None)
            return self._set(job, state="uncertain", transport_outcome=outcome or "gone", note="the transport gave up without a receipt")

    # ------------------------------------------------------------------ after a stop

    def resume(self, max_tries):
        """What a stop left half done. A question the model was answering is asked again while tries are left. An answer
        that was being sent may have gone, so it is uncertain: the same question asked again sends it."""
        with self._write():
            generating = self.db.execute("SELECT * FROM jobs WHERE state='generating'").fetchall()
            sending = self.db.execute("SELECT * FROM jobs WHERE state='sending'").fetchall()
            for job in sending:
                self._set(job, state="uncertain", note="stopped while sending")
            again = [job for job in generating if job["model_tries"] < max_tries]
            for job in again:
                self._set(job, state="received", next_try_at=0, note="stopped while the model worked")
        for job in generating:
            if job["model_tries"] >= max_tries:
                self.answered(job, error_text("interrupted"), "error", "interrupted")
        return {"asked_again": len(again), "given_up": len(generating) - len(again), "uncertain": len(sending)}

    def prune(self, keep_seconds):
        """Rows that are done and older than keep_seconds go, question, answer and all."""
        before = self._now() - keep_seconds
        with self._write():
            gone = self.db.execute("DELETE FROM jobs WHERE state IN ('delivered', 'uncertain', 'failed') AND updated_at<?", (before,)).rowcount
            self.db.execute("DELETE FROM conflicts WHERE at<?", (before,))
        return gone

    # ------------------------------------------------------------------ for the operator

    def summary(self):
        now = self._now()
        states = dict(self.db.execute("SELECT state, COUNT(*) FROM jobs GROUP BY state").fetchall())
        oldest = self.db.execute("SELECT MIN(created_at) FROM jobs WHERE state IN ('received', 'generating')").fetchone()[0]
        return {"states": {state: states.get(state, 0) for state in ("received", "generating", "ready", "sending", "submitted", "delivered", "uncertain", "failed")},
                "oldest_waiting_seconds": None if oldest is None else now - oldest,
                "conflicts": self.db.execute("SELECT COUNT(*) FROM conflicts").fetchone()[0],
                "refused": dict(self.db.execute("SELECT reason, count FROM refusals ORDER BY reason").fetchall())}

    def uncertain(self):
        return self.db.execute("SELECT * FROM jobs WHERE state IN ('uncertain', 'failed') ORDER BY updated_at DESC, rowid").fetchall()

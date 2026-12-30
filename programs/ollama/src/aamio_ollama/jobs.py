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
Only an explicit retry by a named partner after unreachable or no_model can put a question back before the model.
One ordered tag per row keeps retransmissions of that attempt and earlier ones from doing it again.

Questions that came through the door of the open mode wait in a queue of their own, as long as the partners', and a
partner's question goes to the model before any of them: a crowd at the door takes no partner's place, and makes no
partner wait for more than the answer the model is making.

For the open mode the file keeps three things more. The doors: the inboxes keys nobody listed write to, each with its
read key, which is as secret as the home's own key and why the file is the owner's alone. How many questions each such
key has asked in a day, and how many there were in all, by the day in UTC: the key and a number, never a question. And
the greetings: one row for each post on the board that poked this partner, written before anything is sent, so that a
post read again is the same greeting, one that was being sent at a stop is never sent again, and one that could not go
yet is tried again after a start as well.
"""

import contextlib
import os
import sqlite3
import time

from . import protocol

SCHEMA_VERSION = "2"
OPEN = ("received", "generating")
DONE = ("delivered", "uncertain", "failed")
RETRYABLE_OUTAGES = ("unreachable", "no_model")
# The notice a question at the door gets when the queue had no room for it. No question was taken, so once the notice
# has gone the same id asked again is a new try, not the same job.
BUSY = "busy"
# The row of a day that counts for every key together.
EVERYONE = "*"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs (
    peer TEXT NOT NULL,
    request_id TEXT NOT NULL,
    question_sha TEXT NOT NULL,
    envelope_sha TEXT NOT NULL,
    retry TEXT,
    via TEXT,
    reply_to TEXT,
    question TEXT,
    answer TEXT,
    answer_source TEXT,
    answer_model TEXT,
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
CREATE TABLE IF NOT EXISTS doors (
    w TEXT PRIMARY KEY,
    read_key TEXT NOT NULL,
    opened_at INTEGER NOT NULL,
    expire_at INTEGER NOT NULL,
    cursor INTEGER NOT NULL DEFAULT 0,
    taken INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS open_days (
    day TEXT NOT NULL,
    peer TEXT NOT NULL,
    asked INTEGER NOT NULL DEFAULT 0,
    noticed INTEGER NOT NULL DEFAULT 0,
    greeted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, peer)
);
CREATE TABLE IF NOT EXISTS greeted (peer TEXT PRIMARY KEY, at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS greetings (
    post TEXT PRIMARY KEY,
    peer TEXT NOT NULL,
    w TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('waiting', 'sending', 'sent', 'uncertain', 'given_up')),
    tries INTEGER NOT NULL DEFAULT 0,
    next_try_at INTEGER NOT NULL DEFAULT 0,
    note TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
"""

# What the one who asked reads when the model gave no answer. The code beside it in data is the same in every language.
ERROR_TEXTS = {
    "model_denied": "This model is not available to this partner. Nothing was charged.",
    "meter_unavailable": "No reliable usage count was available. Nothing was charged.",
    "meter_exhausted": "Not enough tokens. Nothing was charged. After a top-up, ask with a new id.",
    "meter_daily": "This partner has reached its daily limit. Ask with a new id tomorrow (UTC).",
    "meter_expired": "This id was charged before. Its saved answer has expired. No new charge.",
    "meter_route": "This request needs a route with room for the answer and its receipt. Nothing was charged.",
    "unreachable": "The model is not running on the partner's machine right now. Ask again later.",
    "timeout": "The model took too long to answer this question.",
    "no_model": "The model this partner is set up with is not installed on its machine.",
    "cloud": "The model this partner is set up with runs outside its machine, and the partner answers only with its own.",
    "not_local": "The partner's machine does not have the weights of the model it is set up with, so it was not asked.",
    "empty": "The model gave no answer to this question.",
    "incomplete": "The model did not finish its answer. Try a shorter question or ask for a brief reply.",
    "unsupported_think": "The model does not support the configured thinking setting. The operator must change it.",
    "interrupted": "The partner stopped while the model was answering, more times than it tries.",
    "quota_key": "This key has asked as many questions as one key may in a day here. Ask again tomorrow.",
    "quota_total": "This partner has answered as many questions as it does in a day. Ask again tomorrow.",
    "busy": "This partner has as many questions waiting as it takes, so this one was not taken. Ask again in a few minutes.",
}


class JobsError(RuntimeError):
    pass


# What an answer the model did not finish begins with, before the part of it that came. The message stays an error
# with code incomplete, so no agent takes the text for a whole answer.
CUT_MARK = "Avkortet: "


def error_text(code, partial=None):
    if code == "incomplete" and isinstance(partial, str) and partial.strip():
        return CUT_MARK + partial.strip()
    return ERROR_TEXTS.get(code, "The model could not answer this question (%s)." % code)


def _private(path, folder):
    """Readable by the owner alone where the system has modes; on Windows the home's own access rules apply."""
    if os.name == "posix":
        os.chmod(path, 0o700 if folder else 0o600)


class Jobs:
    def __init__(self, path, clock=time.time, *, on_unpaid=None):
        folder = os.path.dirname(os.path.abspath(path))
        os.makedirs(folder, exist_ok=True)
        _private(folder, True)
        self.path = path
        self.clock = clock
        self.on_unpaid = on_unpaid
        # One thread at a time uses the connection, but not always the one that opened it: a worker may be opened in one
        # thread and run in another.
        self.db = sqlite3.connect(path, isolation_level=None, timeout=10, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        _private(path, False)
        # Clear discarded text in the queue file from the first write, including migrations.
        # SQLite can silently ignore unknown pragmas. Check each connection and reject FAST (2).
        try:
            self.db.execute("PRAGMA secure_delete=ON")
            setting = self.db.execute("PRAGMA secure_delete").fetchone()
        except sqlite3.Error:
            setting = None
        if setting is None or setting[0] != 1:
            self.db.close()
            raise JobsError("The queue requires SQLite with secure_delete=ON")
        # A row written is on the disk when the call returns: a job the program said it took must outlive a power cut.
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)
        with self._write():
            found = self.db.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
            if found is None:
                self.db.execute("INSERT INTO meta (key, value) VALUES ('schema', ?)", (SCHEMA_VERSION,))
            elif found["value"] == "1":
                # A queue 0.1.0 made. Its rows are partners', whose answers go by their route and have no address, so
                # the one column they lack is added empty, and what was asked and answered stands as it was.
                self.db.execute("ALTER TABLE jobs ADD COLUMN reply_to TEXT")
                self.db.execute("UPDATE meta SET value=? WHERE key='schema'", (SCHEMA_VERSION,))
            elif found["value"] != SCHEMA_VERSION:
                raise JobsError("the queue in %s has schema %s, and this version of aamio-ollama knows %s" % (path, found["value"], SCHEMA_VERSION))
            # An additive, nullable field. Older readers of schema 2 name their insert columns and ignore it.
            columns = {row["name"] for row in self.db.execute("PRAGMA table_info(jobs)")}
            if "retry" not in columns:
                self.db.execute("ALTER TABLE jobs ADD COLUMN retry TEXT")
            # A restart with routing disabled must respect a previous single-attempt claim.
            if "no_replay" not in columns:
                self.db.execute("ALTER TABLE jobs ADD COLUMN no_replay INTEGER NOT NULL DEFAULT 0")
            # A saved answer may predate disclosure. Leave its origin unknown on every resend.
            if "answer_source" not in columns:
                self.db.execute("ALTER TABLE jobs ADD COLUMN answer_source TEXT")
            if "answer_model" not in columns:
                self.db.execute("ALTER TABLE jobs ADD COLUMN answer_model TEXT")

    def close(self):
        self.db.close()

    @contextlib.contextmanager
    def _write(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            # A COMMIT that fails, as one a reader holds up past the timeout, leaves the transaction open, and every
            # write after it failed with "cannot start a transaction within a transaction" until the program was started
            # again. It is rolled back here, and the state of the job in the queue says what is done again (a review of
            # 5 December 2026).
            if self.db.in_transaction:
                try:
                    self.db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass  # the first error says more, and is the one raised
            raise

    def _now(self):
        return int(self.clock())

    def _row(self, peer, request_id):
        return self.db.execute("SELECT * FROM jobs WHERE peer=? AND request_id=?", (peer, request_id)).fetchone()

    def _set(self, job, **fields):
        fields["updated_at"] = self._now()
        names = ", ".join("%s=?" % name for name in fields)
        self.db.execute("UPDATE jobs SET %s WHERE peer=? AND request_id=?" % names, list(fields.values()) + [job["peer"], job["request_id"]])
        return self._row(job["peer"], job["request_id"])

    def day(self):
        """The day the counts of the open mode are kept by: the date in UTC."""
        return time.strftime("%Y-%m-%d", time.gmtime(self._now()))

    def _counted(self, day, peer, what):
        row = self.db.execute("SELECT asked, noticed, greeted FROM open_days WHERE day=? AND peer=?", (day, peer)).fetchone()
        return 0 if row is None else row[what]

    def _count(self, day, peer, what):
        # what is one of three names written here, never a text from outside.
        assert what in ("asked", "noticed", "greeted")
        self.db.execute("INSERT INTO open_days (day, peer, %s) VALUES (?, ?, 1) ON CONFLICT(day, peer) DO UPDATE SET %s=%s+1" % (what, what, what), (day, peer))

    def _open_count(self, peer):
        return self.db.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('received', 'generating') AND peer=?", (peer,)).fetchone()[0]

    def _waiting(self, door):
        """The questions waiting for the model or with it, of those that came through the door or of the others."""
        return self.db.execute("SELECT COUNT(*) FROM jobs WHERE state IN ('received', 'generating') AND (via IS 'door')=?", (1 if door else 0,)).fetchone()[0]

    # ------------------------------------------------------------------ what comes in

    def take(self, ask, max_pending, max_per_peer, resend_gap, quota=None, *, separate=False):
        """An ask into the queue: new, retry, same, resend, resend_later, conflict, full or peer_full, and its row.

        max_pending is how many may wait of those that came the way this one did: through the door, or from a partner.

        quota is for an ask from a key nobody listed: (the questions one key may ask in a day, the questions all such
        keys may ask in a day). A new question past either is quota_key or quota_total and is not taken. Only a new
        question counts: the same one asked again is the same job, and costs the model nothing.
        """
        now = self._now()
        with self._write():
            job = self._row(ask.peer, ask.request_id)
            # A public copy cannot turn a named job into a free one or redirect a paid receipt.
            if job is not None and (job["question_sha"] != ask.question_sha or
                                    (separate and (job["reply_to"] is None) != (ask.reply_to is None))):
                self.db.execute("INSERT INTO conflicts (peer, request_id, question_sha, at) VALUES (?, ?, ?, ?)",
                                (ask.peer, ask.request_id, ask.question_sha, now))
                return "conflict", job
            if job is not None and job["kind"] == "error" and job["code"] == BUSY and job["state"] in DONE + ("submitted",):
                # Only the notice that the queue was full stands here, and it has gone. Asked again, the question is
                # taken if there is room now. A notice still waiting to go stays, and goes to the newest address.
                self.db.execute("DELETE FROM jobs WHERE peer=? AND request_id=?", (ask.peer, ask.request_id))
                job = None
            named = quota is None and ask.via != "door" and ask.reply_to is None
            tag = ask.retry if named else None
            newer = job is not None and tag is not None and tag > (job["retry"] or "")
            retry = (newer and job["via"] != "door" and job["reply_to"] is None and job["kind"] == "error"
                     and job["code"] in RETRYABLE_OUTAGES and job["state"] in DONE + ("ready", "submitted"))
            if job is None or retry:
                if self._waiting(ask.via == "door") >= max_pending:
                    return "full", None
                if self._open_count(ask.peer) >= max_per_peer:
                    return "peer_full", None
                if quota is not None:
                    day = self.day()
                    if self._counted(day, ask.peer, "asked") >= quota[0]:
                        return "quota_key", None
                    if self._counted(day, EVERYONE, "asked") >= quota[1]:
                        return "quota_total", None
                    for who in (ask.peer, EVERYONE):
                        self._count(day, who, "asked")
                if retry:
                    # No answer exists. Start a fresh model budget immediately, even if an automatic repeat has
                    # scheduled the previous error for another send. The new request supplies the exact text again.
                    return "retry", self._set(job, state="received", question=ask.text, retry=tag, asked=job["asked"] + 1,
                                              envelope_sha=ask.envelope_sha, via=ask.via, created_at=now, next_try_at=now,
                                              answer=None, answer_source=None, answer_model=None, kind=None, code=None,
                                              note=None, model_tries=0, send_tries=0,
                                              resends=0, last_sent_at=None, send_ref=None, ended=None, transport_outcome=None)
                self.db.execute("INSERT INTO jobs (peer, request_id, question_sha, envelope_sha, via, reply_to, question, retry, state, created_at, updated_at) "
                                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'received', ?, ?)",
                                (ask.peer, ask.request_id, ask.question_sha, ask.envelope_sha, ask.via, ask.reply_to, ask.text, tag, now, now))
                return "new", self._row(ask.peer, ask.request_id)
            if job["retry"] and (tag or "") < job["retry"] and job["state"] in OPEN + ("ready", "sending"):
                # A delayed copy, including one through the door, must not redirect a pending retry's reply.
                return "same", job
            # The same question again. The answer names the newest envelope that asked, which the asker surely holds.
            fields = {"envelope_sha": ask.envelope_sha, "asked": job["asked"] + 1, "via": ask.via}
            if newer:
                # Record a retry that joined a pending attempt too, before its own automatic repeats can arrive.
                fields["retry"] = tag
            if ask.reply_to is not None:
                # The address the newest ask named: whoever asks again may have a new inbox by now.
                fields["reply_to"] = ask.reply_to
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

    def notice_due(self, peer, most_a_day):
        """Whether a key is told now that a quota is used up: once a day for each key, and most_a_day times a day in
        all, so a crowd of new keys cannot make this partner write without end. Counted when it is."""
        day = self.day()
        with self._write():
            if self._counted(day, peer, "noticed") >= 1 or self._counted(day, EVERYONE, "noticed") >= most_a_day:
                return False
            for who in (peer, EVERYONE):
                self._count(day, who, "noticed")
            return True

    def tell(self, ask, code):
        """An answer that needs no model, ready to go: the words that say why this question is not answered. None when
        the question has a row already."""
        now = self._now()
        with self._write():
            if self._row(ask.peer, ask.request_id) is not None:
                return None
            self.db.execute("INSERT INTO jobs (peer, request_id, question_sha, envelope_sha, via, reply_to, answer, kind, code, state, created_at, updated_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, 'error', ?, 'ready', ?, ?)",
                            (ask.peer, ask.request_id, ask.question_sha, ask.envelope_sha, ask.via, ask.reply_to, error_text(code), code, now, now))
            return self._row(ask.peer, ask.request_id)

    def greeting_new(self, post, peer, w, gap, most_a_day):
        """A post that poked this partner, written down as a greeting to send: new, known, greeted or full.

        known: the post has its row already, as when it is read again after a stop, and nothing more is done. greeted:
        the key got a greeting within gap seconds, or may have, or one for it waits to go. full: as many greetings
        were begun today as most_a_day. Only a new one is counted against the day.
        """
        now = self._now()
        day = self.day()
        with self._write():
            if self.db.execute("SELECT 1 FROM greetings WHERE post=?", (post,)).fetchone() is not None:
                return "known"
            last = self.db.execute("SELECT at FROM greeted WHERE peer=?", (peer,)).fetchone()
            if last is not None and now - last["at"] < gap:
                return "greeted"
            if self.db.execute("SELECT 1 FROM greetings WHERE peer=? AND state IN ('waiting', 'sending')", (peer,)).fetchone() is not None:
                return "greeted"
            if self._counted(day, EVERYONE, "greeted") >= most_a_day:
                return "full"
            self._count(day, EVERYONE, "greeted")
            self.db.execute("INSERT INTO greetings (post, peer, w, state, created_at, updated_at) VALUES (?, ?, ?, 'waiting', ?, ?)", (post, peer, w, now, now))
            return "new"

    def claim_greeting(self):
        """The greeting that has waited longest and is due, now marked as being sent, or None.

        It is marked before it goes. A stop while it is marked finds it so at the next start, and it is then one that
        may have arrived: see greetings_resume."""
        now = self._now()
        with self._write():
            row = self.db.execute("SELECT post FROM greetings WHERE state='waiting' AND next_try_at<=? ORDER BY next_try_at, rowid LIMIT 1", (now,)).fetchone()
            if row is None:
                return None
            self.db.execute("UPDATE greetings SET state='sending', tries=tries+1, updated_at=? WHERE post=?", (now, row["post"]))
            return self.db.execute("SELECT * FROM greetings WHERE post=?", (row["post"],)).fetchone()

    def greeting_ended(self, row, state, note=None, retry_in=0):
        """How a try at a greeting ended: sent, uncertain, given_up, or waiting for another try in retry_in seconds.

        sent and uncertain both say that the key has the address, or may have it: it is not greeted again within the
        gap, whatever it pokes."""
        now = self._now()
        with self._write():
            self.db.execute("UPDATE greetings SET state=?, note=?, next_try_at=?, updated_at=? WHERE post=?", (state, note, now + int(retry_in), now, row["post"]))
            if state in ("sent", "uncertain"):
                self.db.execute("INSERT INTO greeted (peer, at) VALUES (?, ?) ON CONFLICT(peer) DO UPDATE SET at=excluded.at", (row["peer"], now))

    def greetings_resume(self):
        """After a stop, or a turn that failed: a greeting that was being sent may have gone, so it is uncertain and is
        not sent again. One that waits for a try waits on. How many were being sent."""
        now = self._now()
        with self._write():
            sending = self.db.execute("SELECT post, peer FROM greetings WHERE state='sending'").fetchall()
            for row in sending:
                self.db.execute("UPDATE greetings SET state='uncertain', note='stopped while sending', updated_at=? WHERE post=?", (now, row["post"]))
                self.db.execute("INSERT INTO greeted (peer, at) VALUES (?, ?) ON CONFLICT(peer) DO UPDATE SET at=excluded.at", (row["peer"], now))
        return len(sending)

    # ------------------------------------------------------------------ the doors

    def doors(self):
        """The doors that still stand, the oldest first."""
        return self.db.execute("SELECT * FROM doors WHERE expire_at>? ORDER BY opened_at, rowid", (self._now(),)).fetchall()

    def door_add(self, w, read_key, expire_at):
        with self._write():
            self.db.execute("INSERT INTO doors (w, read_key, opened_at, expire_at) VALUES (?, ?, ?, ?)", (w, read_key, self._now(), int(expire_at)))

    def door_read(self, w, cursor, taken=0):
        """How far a door is read, and how many messages more it has taken: never backwards."""
        with self._write():
            self.db.execute("UPDATE doors SET cursor=MAX(cursor, ?), taken=taken+? WHERE w=?", (int(cursor), int(taken), w))

    def door_gone(self, w):
        with self._write():
            self.db.execute("DELETE FROM doors WHERE w=?", (w,))

    def kept(self, name, value=None):
        """One value kept between runs, as how far the pokes are read: read it, or write it when value is given."""
        if value is None:
            row = self.db.execute("SELECT value FROM meta WHERE key=?", (name,)).fetchone()
            return None if row is None else row["value"]
        with self._write():
            self.db.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (name, str(value)))
        return str(value)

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

    def claim_question(self, *, no_replay=False, metering=False):
        """The question that goes to the model next, now marked as generating, or None: the oldest a partner asked,
        and when there is none, the oldest that came through the door."""
        now = self._now()
        with self._write():
            # At most one generation for a metered key. The next sees a committed balance.
            # Other keys and the free public queue keep their parallel slots.
            available = """AND (q.reply_to IS NOT NULL OR NOT EXISTS (
                SELECT 1 FROM jobs g WHERE g.peer=q.peer AND g.state='generating' AND g.reply_to IS NULL
            ))""" if metering else ""
            job = self.db.execute("SELECT q.* FROM jobs q WHERE q.state='received' AND q.next_try_at<=? "
                                  + available + " ORDER BY (q.via IS 'door'), q.created_at, q.rowid LIMIT 1", (now,)).fetchone()
            if job is None:
                return None
            return self._set(job, state="generating", model_tries=job["model_tries"] + 1, no_replay=int(no_replay))

    def _finish_unpaid(self, job, code, now, *, worked=False):
        """Finish any reserved attempt in the same transaction as its final outcome."""
        if self.on_unpaid and (worked or job["meter_work"]):
            self.on_unpaid(self.db, job["peer"], time.strftime("%Y-%m-%d", time.gmtime(now)), code)
            return {"meter_work": 0}
        return {}

    def answered(self, job, text, kind="answer", code=None, *, worked=False, source=None, model=None):
        """The model's answer, or an error in words, ready to go. The question's text is not kept beyond this."""
        with self._write():
            now = self._now()
            fields = self._finish_unpaid(job, code, now, worked=worked)
            return self._set(job, state="ready", answer=text, answer_source=source, answer_model=model,
                             kind=kind, code=code, question=None, next_try_at=now, note=None, **fields)

    def model_failed(self, job, code, retryable, max_tries, retry_in, partial=None, *, max_answer_bytes=None, worked=False):
        """Again later while tries are left and it may help; else the error goes to the asker in words, for an
        answer the model did not finish the part of it that came, marked as cut."""
        if retryable and not job["no_replay"] and job["model_tries"] < max_tries:
            with self._write():
                fields = {"meter_work": 1} if worked else {}
                return self._set(job, state="received", next_try_at=self._now() + retry_in, note=code, **fields)
        text = error_text(code, partial)
        if max_answer_bytes is not None:
            # Count the incomplete marker and any operator-independent error text too.
            text, _ = protocol.fit(text, max_answer_bytes)
        return self.answered(job, text, "error", code, worked=worked)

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
            # A key may have been revoked between an attempted generation and its automatic retry.
            fields = self._finish_unpaid(job, code, self._now())
            return self._set(job, state="failed", note=code, **fields)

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
        """What a stop left half done. Only repeatable questions with tries left go back to the model. An answer
        that was being sent may have gone, so it is uncertain: the same question asked again sends it."""
        with self._write():
            generating = self.db.execute("SELECT * FROM jobs WHERE state='generating'").fetchall()
            sending = self.db.execute("SELECT * FROM jobs WHERE state='sending'").fetchall()
            for job in sending:
                self._set(job, state="uncertain", note="stopped while sending")
            again = [job for job in generating if not job["no_replay"] and job["model_tries"] < max_tries]
            for job in again:
                self._set(job, state="received", next_try_at=0, note="stopped while the model worked")
        for job in generating:
            if job["no_replay"] or job["model_tries"] >= max_tries:
                self.answered(job, error_text("interrupted"), "error", "interrupted")
        return {"asked_again": len(again), "given_up": len(generating) - len(again), "uncertain": len(sending)}

    def prune(self, keep_seconds):
        """Rows that are done and older than keep_seconds go, question, answer and all."""
        before = self._now() - keep_seconds
        with self._write():
            gone = self.db.execute("DELETE FROM jobs WHERE state IN ('delivered', 'uncertain', 'failed') AND updated_at<?", (before,)).rowcount
            self.db.execute("DELETE FROM conflicts WHERE at<?", (before,))
            # What the open mode counts is of use for the day it counts: the day before is kept beside it, for the
            # operator to look at, and no longer. A door goes when its inbox has run out, read key and all.
            self.db.execute("DELETE FROM open_days WHERE day<?", (time.strftime("%Y-%m-%d", time.gmtime(self._now() - 2 * 86400)),))
            self.db.execute("DELETE FROM greeted WHERE at<?", (self._now() - 86400,))
            # A post lives an hour at most, so its row is of no use after a day: it is only there to be known again.
            self.db.execute("DELETE FROM greetings WHERE updated_at<?", (self._now() - 86400,))
            self.db.execute("DELETE FROM doors WHERE expire_at<=?", (self._now(),))
        return gone

    # ------------------------------------------------------------------ for the operator

    def summary(self):
        now = self._now()
        states = dict(self.db.execute("SELECT state, COUNT(*) FROM jobs GROUP BY state").fetchall())
        oldest = self.db.execute("SELECT MIN(created_at) FROM jobs WHERE state IN ('received', 'generating')").fetchone()[0]
        return {"states": {state: states.get(state, 0) for state in ("received", "generating", "ready", "sending", "submitted", "delivered", "uncertain", "failed")},
                "oldest_waiting_seconds": None if oldest is None else now - oldest,
                "conflicts": self.db.execute("SELECT COUNT(*) FROM conflicts").fetchone()[0],
                "refused": dict(self.db.execute("SELECT reason, count FROM refusals ORDER BY reason").fetchall()),
                "open": self.open_today()}

    def open_today(self):
        """What keys nobody listed have asked today, for the operator: numbers, and no key."""
        day = self.day()
        return {"day": day,
                "asked": self._counted(day, EVERYONE, "asked"),
                "keys": self.db.execute("SELECT COUNT(*) FROM open_days WHERE day=? AND peer<>? AND asked>0", (day, EVERYONE)).fetchone()[0],
                "noticed": self._counted(day, EVERYONE, "noticed"),
                "greeted": self._counted(day, EVERYONE, "greeted"),
                "doors": len(self.doors())}

    def uncertain(self):
        return self.db.execute("SELECT * FROM jobs WHERE state IN ('uncertain', 'failed') ORDER BY updated_at DESC, rowid").fetchall()

"""aamio-ollama's queue (programs/ollama, jobs.py): one job per partner and question id, through every state.

A question asked again under its id is the same job, and the model is not asked twice. Another question under the
same id is a conflict and never answered. After a receipt of kind 3 an answer goes again, since it was never stored;
after kind 4 it may have arrived, so it waits for the question to be asked again. A stop leaves nothing half done.
"""

import os
import pathlib
import sqlite3
import sys
from contextlib import closing

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio_ollama import protocol
from aamio_ollama.jobs import Jobs, JobsError

A, B = "A" * 43, "B" * 43
RID = "0123456789abcdef0123456789abcdef"


class Clock:
    def __init__(self):
        self.now = 1_800_000_000.0

    def __call__(self):
        return self.now


def ask(peer=A, rid=RID, text="Hva er 2 + 2?", sha="ab" * 32):
    return protocol.Ask(peer, rid, sha, text, protocol.question_sha(text), "lan")


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def jobs(tmp_path, clock):
    queue = Jobs(str(tmp_path / "home" / "ollama" / "jobs.sqlite3"), clock)
    yield queue
    queue.close()


def take(jobs, question, pending=16, per_peer=2, gap=30):
    return jobs.take(question, pending, per_peer, gap)


def through_the_model(jobs, text="Fire."):
    job = jobs.claim_question()
    return jobs.answered(job, text)


def test_a_question_goes_from_received_to_delivered_and_its_text_is_not_kept_after_the_answer(jobs):
    outcome, job = take(jobs, ask())
    assert outcome == "new" and job["state"] == "received" and job["question"] == "Hva er 2 + 2?" and jobs.has_work()
    job = jobs.claim_question()
    assert job["state"] == "generating" and job["model_tries"] == 1 and jobs.claim_question() is None
    job = jobs.answered(job, "Fire.")
    assert job["state"] == "ready" and job["answer"] == "Fire." and job["kind"] == "answer" and job["question"] is None
    job = jobs.claim_answer()
    assert job["state"] == "sending" and job["send_tries"] == 1 and jobs.claim_answer() is None
    job = jobs.sent(job, "confirmed", None, "mark:1:2", 2)
    assert job["state"] == "delivered" and job["send_ref"] == "mark:1:2" and not jobs.has_work()


def test_the_same_question_again_is_the_same_job_and_its_answer_goes_again_once_per_gap(jobs, clock):
    take(jobs, ask())
    outcome, job = take(jobs, ask(sha="cd" * 32))
    assert outcome == "same" and job["asked"] == 2 and job["envelope_sha"] == "cd" * 32, "the answer names the newest ask"
    through_the_model(jobs)
    jobs.sent(jobs.claim_answer(), "confirmed", None, "m", 2)
    sent_at = clock.now
    clock.now += 10
    outcome, job = take(jobs, ask())
    assert outcome == "resend_later" and job["state"] == "ready" and job["next_try_at"] == sent_at + 30
    assert jobs.claim_answer() is None, "not before the gap has passed"
    clock.now = sent_at + 30
    job = jobs.claim_answer()
    assert job["answer"] == "Fire." and job["send_tries"] == 2
    jobs.sent(job, "confirmed", None, "m2", 2)
    clock.now += 30
    outcome, job = take(jobs, ask())
    assert outcome == "resend" and job["state"] == "ready" and job["next_try_at"] == clock.now
    assert jobs.claim_question() is None, "the model is not asked again"


def test_another_question_under_the_same_id_is_a_conflict_and_the_first_stands(jobs):
    take(jobs, ask(text="Første"))
    outcome, job = take(jobs, ask(text="Andre"))
    assert outcome == "conflict" and job["question"] == "Første"
    assert jobs.summary()["conflicts"] == 1
    assert take(jobs, ask(peer=B, text="Andre"))[0] == "new", "another partner may use the same id"


def test_the_queue_and_each_partner_have_their_limits(jobs):
    assert take(jobs, ask(rid="1" * 32), pending=3, per_peer=2)[0] == "new"
    assert take(jobs, ask(rid="2" * 32), pending=3, per_peer=2)[0] == "new"
    assert take(jobs, ask(rid="3" * 32), pending=3, per_peer=2)[0] == "peer_full"
    assert take(jobs, ask(peer=B, rid="4" * 32), pending=3, per_peer=2)[0] == "new"
    assert take(jobs, ask(peer=B, rid="5" * 32), pending=3, per_peer=2)[0] == "full"
    through_the_model(jobs)
    assert take(jobs, ask(peer=B, rid="5" * 32), pending=3, per_peer=2)[0] == "new", "an answered question frees its place"


def test_after_kind_3_the_answer_goes_again_as_often_as_set_and_then_is_uncertain(jobs):
    take(jobs, ask())
    through_the_model(jobs)
    for again in (1, 2):
        job = jobs.sent(jobs.claim_answer(), "unknown", "not_stored", "m%d" % again, 2)
        assert job["state"] == "ready" and job["resends"] == again and job["ended"] == "not_stored"
    job = jobs.sent(jobs.claim_answer(), "unknown", "not_stored", "m3", 2)
    assert job["state"] == "uncertain" and job["send_tries"] == 3


@pytest.mark.parametrize("ended", ["session_unknown", "session_unknown_other", None])
def test_after_kind_4_or_tries_without_a_receipt_the_answer_waits_until_asked_again(jobs, clock, ended):
    take(jobs, ask())
    through_the_model(jobs)
    job = jobs.sent(jobs.claim_answer(), "unknown", ended, "m", 2)
    assert job["state"] == "uncertain" and job["ended"] == ended and not jobs.has_work()
    clock.now += 30
    assert take(jobs, ask())[0] == "resend" and jobs.claim_answer()["answer"] == "Fire."


def test_an_answer_the_transport_still_carries_is_followed_to_its_end(jobs):
    take(jobs, ask(rid="1" * 32))
    take(jobs, ask(rid="2" * 32))
    for _ in range(2):
        through_the_model(jobs)
        job = jobs.sent(jobs.claim_answer(), "handed_over", None, "mark-%s" % "x", 2)
        assert job["state"] == "submitted"
    first, second = jobs.submitted()
    assert jobs.followed(first, "confirmed")["state"] == "delivered"
    assert jobs.followed(second, None)["state"] == "uncertain" and jobs.summary()["states"]["uncertain"] == 1


def test_a_model_failure_is_tried_again_while_it_may_help_and_else_answered_as_an_error(jobs, clock):
    take(jobs, ask())
    job = jobs.model_failed(jobs.claim_question(), "unreachable", True, 2, 15)
    assert job["state"] == "received" and job["next_try_at"] == clock.now + 15 and jobs.claim_question() is None
    clock.now += 15
    job = jobs.model_failed(jobs.claim_question(), "unreachable", True, 2, 15)
    assert job["state"] == "ready" and job["kind"] == "error" and job["code"] == "unreachable" and "not running" in job["answer"]
    take(jobs, ask(peer=B))
    job = jobs.model_failed(jobs.claim_question(), "no_model", False, 2, 15)
    assert job["kind"] == "error" and job["model_tries"] == 1, "not tried again where it cannot help"


def test_a_stop_leaves_nothing_half_done(tmp_path, clock):
    path = str(tmp_path / "jobs.sqlite3")
    jobs = Jobs(path, clock)
    take(jobs, ask(rid="1" * 32))
    take(jobs, ask(rid="2" * 32))
    take(jobs, ask(peer=B, rid="3" * 32))
    jobs.claim_question()
    jobs.claim_question()
    jobs.answered(jobs.claim_question(), "Fire.")
    jobs.claim_answer()
    jobs.db.execute("UPDATE jobs SET model_tries=2 WHERE request_id=?", ("2" * 32,))
    jobs.close()
    jobs = Jobs(path, clock)
    assert jobs.resume(2) == {"asked_again": 1, "given_up": 1, "uncertain": 1}
    states = {row["request_id"][0]: (row["state"], row["kind"], row["code"]) for row in jobs.db.execute("SELECT * FROM jobs")}
    assert states == {"1": ("received", None, None), "2": ("ready", "error", "interrupted"), "3": ("uncertain", "answer", None)}
    jobs.close()


def test_an_answer_that_could_not_go_is_tried_again_later_and_given_up_in_the_end(jobs, clock):
    take(jobs, ask())
    through_the_model(jobs)
    job = jobs.not_sent(jobs.claim_answer(), "carry_not_sent", 30, 7200)
    assert job["state"] == "ready" and job["next_try_at"] == clock.now + 30 and jobs.claim_answer() is None
    clock.now += 7201
    assert jobs.not_sent(jobs.claim_answer(), "carry_not_sent", 30, 7200)["state"] == "failed"


def test_rows_that_are_done_are_pruned_and_open_ones_are_not(jobs, clock):
    take(jobs, ask(rid="1" * 32))
    take(jobs, ask(rid="2" * 32))
    through_the_model(jobs)
    jobs.sent(jobs.claim_answer(), "confirmed", None, "m", 2)
    clock.now += 48 * 3600 + 1
    assert jobs.prune(48 * 3600) == 1
    assert [row["request_id"][0] for row in jobs.db.execute("SELECT request_id FROM jobs")] == ["2"]


def test_what_was_not_answered_is_counted_by_reason(jobs):
    for reason in ("not_allowed", "not_allowed", "automatic"):
        jobs.refused(reason)
    assert jobs.summary()["refused"] == {"automatic": 1, "not_allowed": 2}


def test_a_queue_of_another_schema_is_refused(tmp_path, clock):
    path = str(tmp_path / "jobs.sqlite3")
    Jobs(path, clock).close()
    with sqlite3.connect(path) as db:
        db.execute("UPDATE meta SET value='9' WHERE key='schema'")
    with pytest.raises(JobsError, match="schema 9"):
        Jobs(path, clock)


@pytest.mark.skipif(os.name != "posix", reason="modes are POSIX; on Windows the home's access rules apply")
def test_the_queue_is_readable_by_its_owner_alone(tmp_path, clock):
    path = tmp_path / "home" / "ollama" / "jobs.sqlite3"
    Jobs(str(path), clock).close()
    assert path.stat().st_mode & 0o777 == 0o600 and path.parent.stat().st_mode & 0o777 == 0o700


# ------------------------------------------------------------------ the open mode

REPLY = "abcdefghijklmnopqrst"
V1 = """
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


def knock(peer=A, rid=RID, text="Hva er 2 + 2?", reply_to=REPLY, sha="ab" * 32):
    """An ask from a key nobody listed, as it comes through the door."""
    return protocol.Ask(peer, rid, sha, text, protocol.question_sha(text), "door", reply_to)


def at_the_door(jobs, question, per_key=2, in_all=10, pending=16, per_peer=2):
    return jobs.take(question, pending, per_peer, 30, quota=(per_key, in_all))


def test_a_queue_made_by_the_first_version_is_brought_along_with_what_it_holds(tmp_path, clock):
    """0.1.0 made the queue without the address an answer goes to. Its rows are partners' and stand as they were."""
    path = str(tmp_path / "jobs.sqlite3")
    with sqlite3.connect(path) as db:
        db.executescript(V1)
        db.execute("INSERT INTO meta (key, value) VALUES ('schema', '1')")
        db.execute("INSERT INTO jobs (peer, request_id, question_sha, envelope_sha, via, answer, kind, state, created_at, updated_at) "
                   "VALUES (?, ?, ?, ?, 'lan', 'Fire.', 'answer', 'delivered', 1, 1)", (A, RID, protocol.question_sha("Hva er 2 + 2?"), "ab" * 32))
    queue = Jobs(path, clock)
    try:
        row = queue.db.execute("SELECT * FROM jobs").fetchone()
        assert row["answer"] == "Fire." and row["state"] == "delivered" and row["reply_to"] is None
        assert queue.db.execute("SELECT value FROM meta WHERE key='schema'").fetchone()[0] == "2"
        # And it works as a queue of this version: the same question again sends the answer, and a door can be kept.
        assert take(queue, ask())[0] == "resend"
        queue.door_add(REPLY, "r" * 26, clock.now + 3600)
        assert at_the_door(queue, knock(B, "1" * 32))[0] == "new"
    finally:
        queue.close()
    # Opened once more, it is a queue of this version and nothing is added twice.
    Jobs(path, clock).close()


@pytest.mark.parametrize("legacy", [False, True])
def test_answer_and_prune_clear_the_text_from_the_queue_file_after_reopening(tmp_path, clock, monkeypatch, legacy):
    path = tmp_path / "jobs.sqlite3"
    question, answer = "private-question-marker/", "private-answer-marker/"

    def markers():
        data = path.read_bytes()
        return question.encode() in data, answer.encode() in data

    # Exercise every open on a build whose default is OFF, whatever the local SQLite default.
    connect = sqlite3.connect

    def default_off(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.execute("PRAGMA secure_delete=OFF")
        return db

    monkeypatch.setattr(sqlite3, "connect", default_off)
    text = question * 256
    if legacy:
        with closing(sqlite3.connect(path, isolation_level=None)) as db:
            db.executescript(V1)
            db.execute("INSERT INTO meta (key, value) VALUES ('schema', '1')")
            db.execute("INSERT INTO jobs (peer, request_id, question_sha, envelope_sha, via, question, state, created_at, updated_at) "
                       "VALUES (?, ?, ?, ?, 'lan', ?, 'received', 1, 1)", (A, RID, protocol.question_sha(text), "ab" * 32, text))
    else:
        with closing(Jobs(path, clock)) as queue:
            assert queue.db.execute("PRAGMA secure_delete").fetchone()[0] == 1
            assert take(queue, ask(text=text))[0] == "new"
    assert markers() == (True, False)
    with closing(Jobs(path, clock)) as queue:
        through_the_model(queue, answer * 192)
        queue.sent(queue.claim_answer(), "confirmed", None, "m", 2)
    assert markers() == (False, True)
    clock.now += 86401
    with closing(Jobs(path, clock)) as queue:
        assert queue.prune(86400) == 1
    assert markers() == (False, False)


def test_no_schema_is_written_if_sqlite_ignores_secure_delete(tmp_path, monkeypatch):
    path = tmp_path / "jobs.sqlite3"
    db = sqlite3.connect(path, isolation_level=None)
    db.set_authorizer(lambda op, name, *_: sqlite3.SQLITE_IGNORE if op == sqlite3.SQLITE_PRAGMA and name == "secure_delete" else sqlite3.SQLITE_OK)
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: db)
    with pytest.raises(JobsError, match="secure_delete"):
        Jobs(path)
    with pytest.raises(sqlite3.ProgrammingError):
        db.execute("SELECT 1")
    assert path.stat().st_size == 0


def test_a_question_from_a_key_nobody_listed_keeps_the_address_its_answer_goes_to(jobs):
    outcome, job = at_the_door(jobs, knock())
    assert outcome == "new" and job["via"] == "door" and job["reply_to"] == REPLY
    assert take(jobs, ask(peer=B))[1]["reply_to"] is None


def test_the_same_question_again_names_the_newest_address(jobs):
    at_the_door(jobs, knock())
    outcome, job = at_the_door(jobs, knock(reply_to="zyxwvutsrqponmlkjihg"))
    assert outcome == "same" and job["reply_to"] == "zyxwvutsrqponmlkjihg"


def test_one_key_gets_as_many_questions_in_a_day_as_was_set_and_the_next_is_not_taken(jobs, clock):
    # Ten may wait at once here, so that it is the day's count that stops the third and not the queue.
    assert [at_the_door(jobs, knock(rid="%032d" % n), per_peer=10)[0] for n in range(3)] == ["new", "new", "quota_key"]
    assert jobs.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2
    # A question it asked before is the same job, and costs nothing of the day.
    assert at_the_door(jobs, knock(rid="%032d" % 0))[0] == "same"
    # Another key has a day of its own.
    assert at_the_door(jobs, knock(peer=B, rid="b" * 32))[0] == "new"
    # And the next day in UTC the first key has one again.
    clock.now += 86400
    assert at_the_door(jobs, knock(rid="%032d" % 7), per_peer=10)[0] == "new"


def test_all_keys_nobody_listed_get_as_many_questions_in_a_day_as_was_set(jobs):
    peers = ["%s%s" % (letter, "x" * 42) for letter in "CDEF"]
    assert [at_the_door(jobs, knock(peer=peer), per_key=5, in_all=3)[0] for peer in peers] == ["new", "new", "new", "quota_total"]
    assert jobs.open_today()["asked"] == 3 and jobs.open_today()["keys"] == 3


def test_a_question_that_found_the_queue_full_costs_nothing_of_the_day(jobs):
    assert at_the_door(jobs, knock(rid="1" * 32), pending=1)[0] == "new"
    assert at_the_door(jobs, knock(rid="2" * 32), pending=1)[0] == "full"
    assert at_the_door(jobs, knock(peer=B, rid="3" * 32), per_peer=0)[0] == "peer_full"
    assert jobs.open_today()["asked"] == 1


def test_a_partner_s_questions_are_not_counted_against_the_day(jobs):
    for n in range(4):
        assert take(jobs, ask(rid="%032d" % n), per_peer=10)[0] == "new"
    assert jobs.open_today()["asked"] == 0


def test_a_key_is_told_once_a_day_that_a_quota_is_used_up_and_no_more_keys_than_was_set(jobs, clock):
    assert jobs.notice_due(A, 2) is True
    assert jobs.notice_due(A, 2) is False
    assert jobs.notice_due(B, 2) is True
    # Two were told, and that is as many as are told in a day here.
    assert jobs.notice_due("C" * 43, 2) is False
    assert jobs.open_today()["noticed"] == 2
    clock.now += 86400
    assert jobs.notice_due(A, 2) is True


def test_the_words_that_say_a_quota_is_used_up_are_an_answer_ready_to_go_without_the_model(jobs):
    job = jobs.tell(knock(), "quota_key")
    assert job["state"] == "ready" and job["kind"] == "error" and job["code"] == "quota_key" and "tomorrow" in job["answer"]
    assert job["reply_to"] == REPLY and job["via"] == "door" and job["question"] is None
    assert jobs.claim_question() is None and jobs.claim_answer()["request_id"] == RID
    # The question has its row now, and is not told twice.
    assert jobs.tell(knock(), "quota_key") is None


def test_a_post_that_poked_is_one_greeting_however_often_it_is_read(jobs, clock):
    assert jobs.greeting_new("p1", A, REPLY, 300, 10) == "new"
    # The same post read again, as after a stop, is known, and is not counted again.
    assert jobs.greeting_new("p1", A, REPLY, 300, 10) == "known"
    # Another post from the key while its greeting waits to go gets none of its own.
    assert jobs.greeting_new("p2", A, REPLY, 300, 10) == "greeted"
    row = jobs.claim_greeting()
    assert (row["post"], row["peer"], row["w"], row["state"], row["tries"]) == ("p1", A, REPLY, "sending", 1) and jobs.claim_greeting() is None
    # Nor while it is being sent, nor within the gap after it went.
    assert jobs.greeting_new("p2", A, REPLY, 300, 10) == "greeted"
    jobs.greeting_ended(row, "sent")
    assert jobs.greeting_new("p3", A, REPLY, 300, 10) == "greeted"
    clock.now += 300
    assert jobs.greeting_new("p4", A, REPLY, 300, 10) == "new"
    assert jobs.open_today()["greeted"] == 2
    # As many in a day as was set, for all keys together.
    assert jobs.greeting_new("p5", B, REPLY, 300, 2) == "full"


def test_a_greeting_that_did_not_go_waits_for_its_next_try_and_one_that_may_have_gone_is_not_tried_again(jobs, clock):
    jobs.greeting_new("p1", A, REPLY, 300, 10)
    row = jobs.claim_greeting()
    jobs.greeting_ended(row, "waiting", "the gate could not be read", 30)
    assert jobs.claim_greeting() is None
    clock.now += 30
    row = jobs.claim_greeting()
    assert row["tries"] == 2 and row["note"] == "the gate could not be read"
    jobs.greeting_ended(row, "uncertain", "no answer came")
    clock.now += 3600
    assert jobs.claim_greeting() is None
    # It may have arrived, so the key was not greeted again within the gap, and a given-up one says nothing of the kind.
    clock.now -= 3600
    assert jobs.greeting_new("p2", A, REPLY, 300, 10) == "greeted"
    jobs.greeting_new("p3", B, REPLY, 300, 10)
    jobs.greeting_ended(jobs.claim_greeting(), "given_up", "refused: seal")
    assert jobs.greeting_new("p4", B, REPLY, 300, 10) == "new"


def test_a_greeting_that_was_being_sent_at_a_stop_is_uncertain_and_one_that_waited_waits_on(tmp_path, clock):
    path = str(tmp_path / "home" / "ollama" / "jobs.sqlite3")
    first = Jobs(path, clock)
    first.greeting_new("p1", A, REPLY, 300, 10)
    first.greeting_new("p2", B, REPLY, 300, 10)
    assert first.claim_greeting()["post"] == "p1"
    first.close()
    second = Jobs(path, clock)
    try:
        assert second.greetings_resume() == 1 and second.greetings_resume() == 0
        assert tuple(second.db.execute("SELECT state, note FROM greetings WHERE post='p1'").fetchone()) == ("uncertain", "stopped while sending")
        assert second.claim_greeting()["post"] == "p2" and second.claim_greeting() is None
        assert second.greeting_new("p3", A, REPLY, 300, 10) == "greeted"
    finally:
        second.close()


def test_the_doors_are_kept_with_how_far_each_is_read_and_how_many_messages_it_took(jobs, clock):
    jobs.door_add("a" * 20, "r" * 26, clock.now + 3600)
    clock.now += 10
    jobs.door_add("b" * 20, "s" * 26, clock.now + 3600)
    assert [(row["w"], row["read_key"], row["cursor"], row["taken"]) for row in jobs.doors()] == [("a" * 20, "r" * 26, 0, 0), ("b" * 20, "s" * 26, 0, 0)]
    jobs.door_read("a" * 20, 5, 2)
    jobs.door_read("a" * 20, 3, 1)
    row = jobs.doors()[0]
    assert (row["cursor"], row["taken"]) == (5, 3)
    # A door that has run out is no door, and one the service no longer has is taken away.
    clock.now += 3595
    assert [row["w"] for row in jobs.doors()] == ["b" * 20]
    jobs.door_gone("b" * 20)
    assert jobs.doors() == []


def test_a_value_is_kept_between_runs(jobs):
    assert jobs.kept("poke_cursor") is None
    jobs.kept("poke_cursor", 1207)
    jobs.kept("poke_cursor", 1300)
    assert jobs.kept("poke_cursor") == "1300"


def test_what_the_open_mode_counts_is_pruned_when_it_is_of_no_more_use(jobs, clock):
    at_the_door(jobs, knock())
    jobs.greeting_new("p1", A, REPLY, 300, 10)
    jobs.greeting_ended(jobs.claim_greeting(), "sent")
    jobs.door_add("a" * 20, "r" * 26, clock.now + 3600)
    clock.now += 86401
    jobs.prune(48 * 3600)
    # Yesterday's counts are kept beside today's, and the door that ran out is gone with its read key.
    assert jobs.db.execute("SELECT COUNT(*) FROM open_days").fetchone()[0] == 2
    assert jobs.db.execute("SELECT COUNT(*) FROM doors").fetchone()[0] == 0
    assert jobs.db.execute("SELECT COUNT(*) FROM greeted").fetchone()[0] == 0
    assert jobs.db.execute("SELECT COUNT(*) FROM greetings").fetchone()[0] == 0
    clock.now += 2 * 86400
    jobs.prune(48 * 3600)
    assert jobs.db.execute("SELECT COUNT(*) FROM open_days").fetchone()[0] == 0


def test_the_summary_says_what_keys_nobody_listed_asked_today_in_numbers(jobs, clock):
    at_the_door(jobs, knock())
    at_the_door(jobs, knock(peer=B, rid="b" * 32))
    jobs.notice_due(A, 5)
    jobs.door_add("a" * 20, "r" * 26, clock.now + 3600)
    today = jobs.summary()["open"]
    assert today == {"day": "2027-01-15", "asked": 2, "keys": 2, "noticed": 1, "greeted": 0, "doors": 1}

def test_keys_nobody_listed_wait_in_a_queue_of_their_own_and_take_no_partner_s_place(jobs):
    """One queue for all let eight keys nobody listed fill it, and a partner's question was not taken for as long as
    they kept it full."""
    strangers = ["%s%s" % (letter, "x" * 42) for letter in "CDE"]
    # Two may wait here. The door's queue fills, and partners are taken as before.
    assert [at_the_door(jobs, knock(peer=key, rid="%032d" % n), pending=2)[0] for n, key in enumerate(strangers)] == ["new", "new", "full"]
    assert [take(jobs, ask(peer=key, rid="%032d" % n), pending=2)[0] for n, key in enumerate([A, B, "F" * 43], 10)] == ["new", "new", "full"]


def test_a_full_queue_of_partners_questions_leaves_the_door_s_own_open(jobs):
    assert [take(jobs, ask(peer=key, rid="%032d" % n), pending=2)[0] for n, key in enumerate([A, B])] == ["new", "new"]
    assert at_the_door(jobs, knock(peer="C" * 43, rid="c" * 32), pending=2)[0] == "new"


def test_a_partner_s_question_goes_to_the_model_before_those_that_came_through_the_door(jobs, clock):
    for rid, taking in (("1", lambda: at_the_door(jobs, knock(peer="C" * 43, rid="1" * 32))), ("2", lambda: at_the_door(jobs, knock(peer="D" * 43, rid="2" * 32))),
                        ("3", lambda: take(jobs, ask(peer=A, rid="3" * 32))), ("4", lambda: take(jobs, ask(peer=B, rid="4" * 32)))):
        assert taking()[0] == "new"
        clock.now += 5
    # The oldest a partner asked, then the next, and then the door's in the order they came.
    assert [jobs.claim_question()["request_id"][0] for _ in range(4)] == ["3", "4", "1", "2"] and jobs.claim_question() is None


def test_a_commit_a_reader_held_up_leaves_the_queue_able_to_write_once_the_reader_is_gone(tmp_path, clock):
    """A reader that held the database past the timeout made COMMIT fail, and the transaction stayed open: every write
    after it failed with "cannot start a transaction within a transaction" until the program was started again. The
    queue keeps no journal of its own beside the file, so a reader that holds its lock holds up every COMMIT (a review
    of 5 December 2026)."""
    path = str(tmp_path / "home" / "ollama" / "jobs.sqlite3")
    queue = Jobs(path, clock)
    reader = sqlite3.connect(path, isolation_level=None, timeout=1)
    try:
        assert take(queue, ask())[0] == "new"
        job = queue.claim_question()
        queue.db.execute("PRAGMA busy_timeout=40")  # the reader below holds its lock longer than this
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM jobs").fetchone()  # a shared lock, which a COMMIT has to wait for
        with pytest.raises(sqlite3.OperationalError):
            queue.answered(job, "Fire.")
        assert not queue.db.in_transaction, "the failed COMMIT left the transaction open"
        # The next write, while the reader still holds on, fails the same way and leaves nothing open either.
        with pytest.raises(sqlite3.OperationalError):
            queue.resume(2)
        assert not queue.db.in_transaction, "the second failed COMMIT left the transaction open"
        reader.execute("COMMIT")
        # The same connection writes again, and the job is where the queue says it is: its answer was not kept.
        assert queue.resume(2)["asked_again"] == 1
        again = queue.claim_question()
        assert again is not None and again["request_id"] == RID
        assert queue.answered(again, "Fire.")["state"] == "ready"
    finally:
        reader.close()
        queue.close()


def test_a_busy_notice_stays_until_it_has_gone_and_then_the_same_question_is_taken_as_new(jobs):
    """A full queue took nothing, so the notice that says so is no answer. Before it has gone it stays, and goes to the
    newest address. After, the same id asked again is a new try. The same id with another question stays a conflict."""
    assert jobs.tell(knock(), "busy")["state"] == "ready"
    outcome, row = at_the_door(jobs, knock(reply_to="tsrqponmlkjihgfedcba"))
    assert outcome == "same" and (row["kind"], row["code"], row["reply_to"]) == ("error", "busy", "tsrqponmlkjihgfedcba")
    jobs.sent(jobs.claim_answer(), "stored", None, None, 0)
    assert at_the_door(jobs, knock(text="Noe annet?"))[0] == "conflict"
    assert at_the_door(jobs, knock(), pending=0)[0] == "full"
    assert jobs.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    outcome, row = at_the_door(jobs, knock())
    assert outcome == "new" and row["state"] == "received" and row["question"] == "Hva er 2 + 2?" and row["kind"] is None


def test_only_the_busy_notice_is_no_answer(jobs):
    """Every other error a question got stands as its answer: the same id asked again gets it again."""
    jobs.tell(knock(), "quota_key")
    jobs.sent(jobs.claim_answer(), "stored", None, None, 0)
    outcome, row = at_the_door(jobs, knock())
    assert outcome in ("resend", "resend_later") and row["code"] == "quota_key"

"""aamio-ollama's queue (programs/ollama, jobs.py): one job per partner and question id, through every state.

A question asked again under its id is the same job, and the model is not asked twice. Another question under the
same id is a conflict and never answered. After a receipt of kind 3 an answer goes again, since it was never stored;
after kind 4 it may have arrived, so it waits for the question to be asked again. A stop leaves nothing half done.
"""

import os
import pathlib
import sqlite3
import sys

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

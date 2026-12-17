"""Only a new, explicit retry by a partner may reopen a known model outage."""

from dataclasses import replace
from pathlib import Path
import sqlite3
import sys

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio_ollama import client, protocol
from aamio_ollama.config import Config
from aamio_ollama.jobs import Jobs
from aamio_ollama.model import ModelError
from aamio_ollama.worker import Worker

PEER = "A" * 43
RID = "1" * 32
FIRST, SECOND, THIRD = ("0" * 31 + n for n in "123")


def entry(retry=None, sha="a", question="Hvor mange er to pluss to?"):
    data = protocol.ask_data(RID)
    if retry is not None:
        data["ollama"]["retry"] = retry
    return {"from_key": PEER, "sha256": sha * 64, "verified": True, "known_contact": True, "encrypted": True,
            "via": "lan", "body": {"data": data, "text": question}}


def ask(*args, **kwargs):
    value, problem = protocol.parse_ask(entry(*args, **kwargs), {PEER}, 4096)
    assert problem is None
    return value


@pytest.fixture
def jobs(tmp_path):
    queue = Jobs(str(tmp_path / "jobs.sqlite3"), clock=lambda: 1_800_000_000)
    try:
        yield queue
    finally:
        queue.close()


def fail(jobs, code="unreachable"):
    job = jobs.claim_question()
    assert job["model_tries"] == 1
    jobs.model_failed(job, code, False, 1, 15)
    return jobs.sent(jobs.claim_answer(), "confirmed", None, "old-mark", 2)


@pytest.mark.parametrize("code", ["no_model", "unreachable"])
def test_worker_retries_a_known_outage_once_and_keeps_a_success(tmp_path, jobs, monkeypatch, code):
    calls, sent = [], []

    def chat(port, model, system, question, *args):
        calls.append(question)
        if len(calls) == 1:
            raise ModelError(code, "not available", code == "unreachable")
        return "Fire."

    class Peer:
        def read(self, **kwargs):
            return self.incoming

        def send(self, peer, text, data, answers):
            sent.append((text, data["ollama"], answers))
            return {"status": "confirmed", "mark": "confirmed-mark"}

    worker = Worker(Config(str(tmp_path), "test", (PEER,), model_tries=1), chat=chat)
    worker.jobs, worker.rt = jobs, Peer()
    monkeypatch.setattr(worker, "route", lambda peer: (None, None))
    monkeypatch.setattr(worker, "_who", lambda peer: "asker")
    worker.rt.incoming = [entry()]
    worker.intake(0)
    assert worker.answer_next() and worker.deliver_next()
    assert sent[0][1]["code"] == code
    # An automatic resend may already have scheduled the old error to go again. An explicit
    # retry takes its place. A delayed untagged ask cannot steal the newest reference.
    worker.rt.incoming = [entry(sha="b"), entry(FIRST, "c"), entry(FIRST, "d"), entry(sha="e")]
    worker.intake(0)
    assert not worker.deliver_next()
    assert worker.answer_next() and worker.deliver_next()
    assert len(calls) == 2 and calls[0] == calls[1]
    assert sent[1] == ("Fire.", protocol.reply_data(RID)["ollama"], "d" * 64)
    worker.rt.incoming = [entry(SECOND, "f")]
    worker.intake(0)
    assert not worker.answer_next()
    row = jobs.db.execute("SELECT * FROM jobs").fetchone()
    assert row["state"] == "ready" and row["answer"] == "Fire." and row["question"] is None


def test_old_retry_never_reopens_a_later_failure_even_after_restart(jobs):
    jobs.take(ask(FIRST), 4, 2, 30)
    fail(jobs)
    assert jobs.take(ask(FIRST, "b"), 4, 2, 30)[0] == "resend_later"
    assert jobs.claim_question() is None
    outcome, row = jobs.take(ask(SECOND, "c"), 4, 2, 30)
    assert outcome == "retry" and row["question"] == ask().text
    assert row["model_tries"] == row["send_tries"] == row["resends"] == 0
    for field in ("code", "answer", "kind", "transport_outcome", "ended", "send_ref", "last_sent_at"):
        assert row[field] is None
    fail(jobs)
    jobs.close()
    restarted = Jobs(jobs.path, jobs.clock)
    try:
        for token in (SECOND, FIRST, None):
            restarted.take(ask(token, "d"), 4, 2, 30)
            assert restarted.claim_question() is None
        assert restarted.take(ask(THIRD, "e"), 4, 2, 30)[0] == "retry"
        assert restarted.claim_question()["envelope_sha"] == "e" * 64
    finally:
        restarted.close()


def test_an_explicit_retry_checks_conflict_and_queue_limits(jobs):
    jobs.take(ask(), 1, 1, 30)
    fail(jobs)
    assert jobs.take(ask(FIRST, "b", "different"), 1, 1, 30)[0] == "conflict"
    jobs.take(replace(ask(), request_id="9" * 32), 1, 1, 30)
    assert jobs.take(ask(FIRST, "b"), 1, 1, 30)[0] == "full"
    assert jobs.take(ask(FIRST, "b"), 2, 1, 30)[0] == "peer_full"
    jobs.answered(jobs.claim_question(), "done")
    assert jobs.take(ask(FIRST, "b"), 1, 1, 30)[0] == "retry"


def test_a_newer_tag_during_generation_joins_without_resetting_the_model_budget(jobs):
    jobs.take(ask(FIRST), 1, 1, 30)
    generating = jobs.claim_question()
    assert jobs.take(ask(SECOND, "b"), 1, 1, 30)[0] == "same"
    for delayed in (ask(FIRST, "c"), ask(sha="d"), replace(ask(), via="door", reply_to="a" * 20)):
        _, row = jobs.take(delayed, 1, 1, 30, quota=(1, 1) if delayed.via == "door" else None)
        assert row["retry"] == SECOND and row["envelope_sha"] == "b" * 64 and row["via"] == "lan"
    assert jobs.claim_question() is None
    # The model finishes the claim taken before SECOND came. Neither tag may consume a new budget.
    jobs.model_failed(generating, "unreachable", True, 1, 15)
    reply = jobs.claim_answer()
    assert reply["envelope_sha"] == "b" * 64 and reply["model_tries"] == 1
    jobs.sent(reply, "handed_over", None, "pending", 2)
    for stale in (FIRST, SECOND, None):
        jobs.take(ask(stale, "e"), 1, 1, 30)
        assert jobs.claim_question() is None
    assert jobs.take(ask(THIRD, "f"), 1, 1, 30)[0] == "retry"


def test_an_existing_v2_outage_recovers_without_losing_the_saved_record(tmp_path):
    path = str(tmp_path / "v2.sqlite3")
    queue = Jobs(path)
    queue.take(ask(), 1, 1, 30)
    fail(queue)
    queue.close()
    # Simulate an older schema 2 without the optional tag, also on SQLite before DROP COLUMN.
    with sqlite3.connect(path) as db:
        columns = ", ".join(row[1] for row in db.execute("PRAGMA table_info(jobs)") if row[1] != "retry")
        db.execute("CREATE TABLE legacy AS SELECT %s FROM jobs" % columns)
        db.execute("DROP TABLE jobs")
        db.execute("ALTER TABLE legacy RENAME TO jobs")
    queue = Jobs(path)
    try:
        outcome, row = queue.take(ask(FIRST, "b"), 1, 1, 30)
        assert outcome == "retry" and row["asked"] == 2 and row["retry"] == FIRST
        assert queue.claim_question()["question"] == ask().text
    finally:
        queue.close()


@pytest.mark.parametrize("code", ["timeout", "interrupted", "cloud", "not_local", "quota_key", "quota_total"])
def test_other_errors_are_not_reopened(jobs, code):
    jobs.take(ask(), 4, 2, 30)
    fail(jobs, code)
    outcome, row = jobs.take(ask(FIRST, "b"), 4, 2, 30)
    assert outcome == "resend_later" and row["code"] == code and jobs.claim_question() is None


def test_door_retries_cannot_reopen_a_job_or_bypass_quotas(jobs):
    door = replace(ask(), via="door", reply_to="a" * 20)
    jobs.take(door, 4, 2, 30, quota=(1, 1))
    fail(jobs)
    assert jobs.take(replace(door, retry=FIRST), 4, 2, 30, quota=(1, 1))[0] == "resend_later"
    assert jobs.take(ask(SECOND, "b"), 4, 2, 30)[0] == "same"
    assert jobs.claim_question() is None and jobs.open_today()["asked"] == 1


def test_retry_is_optional_and_a_fixed_size_ordered_token(monkeypatch):
    assert protocol.ask_data(RID) == {"ollama": {"v": 1, "kind": "ask", "id": RID}}
    dates = iter([1_800_000_000_000_000_001, 1_800_000_000_000_000_002])
    monkeypatch.setattr(protocol.time, "time_ns", lambda: next(dates))
    one, two = protocol.new_retry(), protocol.new_retry()
    assert protocol.ID.fullmatch(one) and protocol.ID.fullmatch(two) and one < two
    assert protocol.ask_data(RID, retry=one) == entry(one)["body"]["data"]
    assert ask(one).retry == one
    for bad in ("", False, 12, {}, [], "A" * 32, "a" * 33):
        assert protocol.parse_ask(entry(bad), {PEER}, 4096) == (None, "bad_retry")


@pytest.mark.parametrize("code", ["unreachable", "no_model"])
def test_client_repeats_one_retry_tag_and_ignores_an_earlier_outage(monkeypatch, code):
    tags = iter((FIRST, SECOND))
    monkeypatch.setattr(protocol, "new_retry", lambda: next(tags))
    now, sent = 0, []

    class Terminal:
        def partner_by_name(self, name):
            return {"name": name, "key": PEER}

        def send(self, key, question, data):
            sent.append(data["ollama"].copy())
            return {"sha256": str(len(sent)) * 64}

        def read(self, wait):
            nonlocal now
            now += wait

            def reply(kind, ref):
                data = protocol.reply_data(RID, kind, code if kind == "error" else None)
                return {"from_key": PEER, "verified": True, "body": {"text": kind, "data": data, "re": ref * 64}}

            if len(sent) == 1:
                return [reply("error", "0")]  # a stale error
            if len(sent) == 2:
                return [reply("error", "2")]  # this attempt still failed
            return [reply("error", "2"), reply("answer", "0")]  # a saved answer still counts

    def run():
        return client.ask(Terminal(), "model", ask().text, request_id=RID, wait=20, every=5, clock=lambda: now)

    error = run()
    assert error["kind"] == "error" and error["re"] == "2" * 64 and error["other_messages"] == 1
    result = run()
    assert result["kind"] == "answer" and result["other_messages"] == 1
    assert [spec["retry"] for spec in sent] == [FIRST, FIRST, SECOND]
    assert all(spec["id"] == RID for spec in sent)

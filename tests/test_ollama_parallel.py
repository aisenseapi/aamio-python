"""Parallel model calls with a real temporary queue and no sockets or GPU."""

from collections import Counter
from pathlib import Path
import sqlite3
import sys
import threading
import time

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio_ollama import protocol
from aamio_ollama.config import ConfigError, parse
from aamio_ollama.model import ModelError
from aamio_ollama.worker import Worker


PEER = "A" * 43
OTHER = "B" * 43


def test_parallelism_is_opt_in_and_bounded():
    raw = {"home": "partner", "model": "test:1b"}
    assert parse(raw).model_parallel == 1
    for count in (1, 2, 3, 32):
        assert parse(dict(raw, model_parallel=count)).model_parallel == count
    for invalid in (False, True, 0, -1, 33, 2.0, "3", None):
        with pytest.raises(ConfigError, match="model_parallel"):
            parse(dict(raw, model_parallel=invalid))


class LocalRuntime:
    def __init__(self):
        self.incoming = []
        self.sent = []
        self.threads = set()

    def start(self, require_inbox):
        pass

    def close(self):
        pass

    def name_for_key(self, key):
        return "peer"

    def ask(self, n, peer=PEER, envelope=None, request=None):
        self.incoming.append({"from_key": peer, "sha256": envelope or ("%064x" % n),
                              "verified": True, "known_contact": True, "encrypted": True, "via": "lan",
                              "body": {"text": str(n), "data": protocol.ask_data("%032x" % (request or n))}})

    def read(self, **kwargs):
        self.threads.add(threading.get_ident())
        pending, self.incoming = self.incoming, []
        return pending

    def send(self, peer, text, data, answers):
        self.threads.add(threading.get_ident())
        self.sent.append((peer, text, data["ollama"], answers))
        return {"status": "confirmed"}


class BlockedCalls:
    """Let the test decide which model call returns first, independently of the scheduler."""

    def __init__(self):
        self.entered = {n: threading.Event() for n in range(1, 6)}
        self.release = {n: threading.Event() for n in self.entered}
        self.calls = []
        self.fail = set()

    def __call__(self, port, model, system, question, *args, **kwargs):
        number = int(question)
        self.calls.append(number)
        self.entered[number].set()
        if not self.release[number].wait(10):
            raise RuntimeError("a model call blocked the worker loop")
        if number in self.fail:
            raise ModelError("no_model", "missing", False)
        return "answer " + question


@pytest.fixture
def partner(tmp_path, monkeypatch, request):
    runtime, chat = LocalRuntime(), BlockedCalls()
    slots = getattr(request, "param", 2)
    config = parse({"home": str(tmp_path), "model": "test:1b", "allowed_keys": [PEER, OTHER],
                    "model_parallel": slots, "max_pending": slots + 1, "max_pending_per_peer": slots + 1})
    worker = Worker(config, runtime_factory=lambda: runtime, chat=chat)
    monkeypatch.setattr(worker, "route", lambda peer: (None, None))
    worker.open()
    sql_threads = set()
    worker.jobs.db.set_trace_callback(lambda statement: sql_threads.add(threading.get_ident()))
    try:
        yield worker, runtime, chat
    finally:
        for event in chat.release.values():
            event.set()
        if worker.jobs is not None:
            worker.close()
    assert sql_threads == runtime.threads == {threading.get_ident()}


def advance(worker, until):
    deadline = time.monotonic() + 5
    while not until():
        assert time.monotonic() < deadline, "the worker did not make progress"
        worker.step(wait=0)


@pytest.mark.parametrize("partner", [3, 4], indirect=True)
def test_more_slots_are_used_as_work_arrives(partner):
    worker, rt, chat = partner
    slots = worker.config.model_parallel
    for n in range(1, slots + 1):
        rt.ask(n)
        worker.step(wait=0)
        assert chat.entered[n].wait(3)
        assert worker.jobs.summary()["states"]["generating"] == n
    for n in reversed(range(1, slots + 1)):
        chat.release[n].set()
        advance(worker, lambda: len(rt.sent) == slots + 1 - n)
        assert rt.sent[-1][1] == "answer %d" % n
    assert sorted(chat.calls) == list(range(1, slots + 1))


def test_shorter_question_finishes_first_and_another_takes_its_slot(partner):
    worker, rt, chat = partner
    for n in (1, 2, 3, 4):
        rt.ask(n)
    worker.step(wait=0)
    assert chat.entered[1].wait(3) and chat.entered[2].wait(3)
    summary = worker.jobs.summary()
    assert summary["states"]["generating"] == 2
    assert summary["states"]["received"] == 1
    assert summary["refused"]["full"] == 1
    assert not chat.entered[3].is_set()
    # Same caller and request, new envelope. Only the latest reference should be answered.
    rt.ask(1, envelope="c" * 64)
    worker.step(wait=0)
    chat.release[2].set()
    advance(worker, lambda: len(rt.sent) == 1 and chat.entered[3].is_set())
    assert not chat.release[1].is_set()
    assert rt.sent == [(PEER, "answer 2", protocol.reply_data("%032x" % 2)["ollama"], "%064x" % 2)]
    chat.release[1].set()
    chat.release[3].set()
    advance(worker, lambda: len(rt.sent) == 3)
    assert (PEER, "answer 1", protocol.reply_data("%032x" % 1)["ollama"], "c" * 64) in rt.sent
    assert (PEER, "answer 3", protocol.reply_data("%032x" % 3)["ollama"], "%064x" % 3) in rt.sent
    assert sorted(chat.calls) == [1, 2, 3]
    assert worker.jobs.summary()["states"]["delivered"] == 3


def test_same_id_from_different_peers_and_one_model_error(partner):
    worker, rt, chat = partner
    rt.ask(1)
    rt.ask(2, peer=OTHER, request=1)
    chat.fail.add(2)
    worker.step(wait=0)
    assert chat.entered[1].wait(3) and chat.entered[2].wait(3)
    chat.release[2].set()
    advance(worker, lambda: len(rt.sent) == 1)
    peer, _, spec, ref = rt.sent[0]
    assert (peer, spec, ref) == (OTHER, protocol.reply_data("%032x" % 1, "error", "no_model")["ollama"], "%064x" % 2)
    chat.release[1].set()
    advance(worker, lambda: len(rt.sent) == 2)
    assert rt.sent[1] == (PEER, "answer 1", protocol.reply_data("%032x" % 1)["ollama"], "%064x" % 1)
    assert sorted(chat.calls) == [1, 2]


def test_storage_failure_during_collection_reuses_the_model_result(partner, monkeypatch):
    worker, rt, chat = partner
    rt.ask(1)
    rt.ask(2)
    worker.step(wait=0)
    assert chat.entered[1].wait(3) and chat.entered[2].wait(3)
    original = worker.jobs.answered

    def blocked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(worker.jobs, "answered", blocked)
    chat.release[1].set()
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        advance(worker, lambda: bool(rt.sent))
    monkeypatch.setattr(worker.jobs, "answered", original)
    worker.stumbled = True
    chat.release[2].set()
    advance(worker, lambda: len(rt.sent) == 2)
    assert sorted(msg[1] for msg in rt.sent) == ["answer 1", "answer 2"]
    assert sorted(chat.calls) == [1, 2]


@pytest.mark.parametrize("action", ["close", "pick_up"])
def test_completed_calls_are_persisted_before_recovery_or_shutdown(partner, action):
    worker, rt, chat = partner
    for n in (1, 2, 3):
        rt.ask(n)
    worker.step(wait=0)
    assert chat.entered[1].wait(3) and chat.entered[2].wait(3)
    chat.release[1].set()
    chat.release[2].set()
    # No further step to gather the results before recovery.
    if action == "close":
        worker.close()
        worker.open()
    else:
        worker.pick_up()
    assert not rt.sent
    rows = worker.jobs.db.execute("SELECT state, model_tries, answer FROM jobs ORDER BY request_id")
    assert [tuple(row) for row in rows] == [("ready", 1, "answer 1"), ("ready", 1, "answer 2"), ("received", 0, None)]
    chat.release[3].set()
    advance(worker, lambda: len(rt.sent) == 3)
    assert sorted(chat.calls) == [1, 2, 3]
    assert Counter(msg[1] for msg in rt.sent) == Counter(["answer 1", "answer 2", "answer 3"])

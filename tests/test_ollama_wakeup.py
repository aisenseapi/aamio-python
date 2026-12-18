"""Exercise the production Worker loop and Door queue without network calls or a model."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import queue
import sqlite3
import sys
import threading
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio_ollama.config import parse
from aamio_ollama.door import Door
from aamio_ollama.protocol import Ask
from aamio_ollama.worker import Worker


POKE = ("poke", {"seq": 1})
MESSAGE = ("message", "a" * 20, {"seq": 2})
GONE = ("gone", "a" * 20, "expired")


class ObservedQueue(queue.Queue):
    """Synchronise on the blocking read, without guessing when the worker will arrive."""

    def __init__(self):
        super().__init__()
        self.waiting = threading.Event()
        self.waits = []
        self.on_timeout = None

    def get(self, block=True, timeout=None):
        if block and timeout != 0:
            self.waits.append(timeout)
            self.waiting.set()
            if self.on_timeout:
                self.on_timeout()
                raise queue.Empty
        return super().get(block, timeout)


@pytest.fixture
def partner(tmp_path, request):
    settings = {"home": str(tmp_path), "model": "test:1b", "open": True, "poke": True}
    settings.update(getattr(request, "param", {}))
    config = parse(settings)
    reads = []
    runtime = SimpleNamespace(keys=SimpleNamespace(public="A" * 43, hash="b" * 64),
                              start=lambda require_inbox: None, close=lambda: None,
                              name_for_key=lambda key: "peer", read=lambda wait, limit: reads.append(wait) or [])
    door = Door(config, runtime.keys, None, lambda: None)
    door.heard = ObservedQueue()
    door.open = lambda: door
    door.tend = lambda: "a" * 20
    observed = []
    with Worker(config, runtime_factory=lambda: runtime, door_factory=lambda rt: door,
                chat=lambda *args: "reply") as worker:
        worker.came = observed.append
        yield worker, door.heard, reads, observed


@pytest.mark.parametrize("event", [POKE, MESSAGE])
def test_arrival_wakes_the_current_turn(partner, event):
    worker, heard, reads, observed = partner
    with ThreadPoolExecutor(max_workers=1) as pool:
        turn = pool.submit(worker.step, 10)
        try:
            assert heard.waiting.wait(3)
            assert reads == [0]
            heard.put(event)
            turn.result(timeout=3)
        finally:
            if not turn.done():
                heard.put(GONE)
    assert observed == [event]
    assert heard.waits == [10]


def test_prequeued_events_drain_in_order_with_no_second_wait(partner):
    worker, heard, reads, observed = partner
    for event in (POKE, MESSAGE, GONE):
        heard.put(event)
    worker.step()
    worker.step(wait=0)
    assert reads == [0, 0]
    assert observed == [POKE, MESSAGE, GONE]
    assert heard.waits == [2]


def test_idle_turn_stops_after_one_bounded_wait(partner):
    worker, heard, reads, observed = partner
    stop = threading.Event()
    heard.on_timeout = stop.set
    with ThreadPoolExecutor(max_workers=1) as pool:
        run = pool.submit(worker.run, stop)
        try:
            run.result(timeout=3)
        finally:
            stop.set()
    assert reads == [0]
    assert heard.waits == [2]
    assert not observed


@pytest.mark.parametrize("partner", [{"allowed_keys": ["B" * 43]}], indirect=True)
def test_mixed_mode_keeps_the_home_wait_and_never_waits_twice(partner):
    worker, heard, reads, observed = partner
    heard.put(POKE)
    worker.step()
    assert reads == [2]
    assert not heard.waits
    assert observed == [POKE]


def test_held_work_is_retried_before_new_arrivals_without_sleeping(partner):
    worker, heard, reads, observed = partner
    heard.put(POKE)
    heard.put(MESSAGE)

    def fail(event):
        raise sqlite3.OperationalError("database busy")

    worker.came = fail
    with pytest.raises(sqlite3.OperationalError):
        worker.step(wait=0)
    worker.stumbled = True
    worker.came = observed.append
    heard.put(GONE)
    worker.step()
    assert observed == [POKE, MESSAGE, GONE]
    assert reads == [0, 0]
    assert not heard.waits


def enqueue(worker):
    ask = Ask("B" * 43, "c" * 32, "d" * 64, "question", "e" * 64, "door", "b" * 20)
    assert worker.jobs.take(ask, 4, 2, 0)[0] == "new"


def test_ready_question_and_answer_both_skip_wait(partner):
    worker, heard, reads, _ = partner
    enqueue(worker)
    worker.send_open = lambda *args: ("stored", None)
    assert worker.step()
    assert worker.step()
    assert worker.jobs.summary()["states"]["delivered"] == 1
    assert reads == [0, 0]
    assert not heard.waits


@pytest.mark.parametrize("partner", [{"model_parallel": 2}], indirect=True)
def test_active_model_does_not_block_on_either_input(partner):
    worker, heard, reads, observed = partner
    release = threading.Event()
    worker.chat = lambda *args: release.wait(10) and "reply"
    enqueue(worker)
    try:
        assert worker.step()
        heard.put(POKE)
        worker.step()
        assert observed == [POKE]
        assert reads == [0, 0]
        assert not heard.waits
    finally:
        release.set()

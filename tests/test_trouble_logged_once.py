"""The same trouble in the same words goes to the log once, and again after ten minutes with how many times it came.

Field round 3, 16 December 2026: an owner with no service in reach logged every two seconds that its inbox could not be
opened again, over a hundred lines in five minutes, and the lines of its transports drowned in them. What a read says
under attention is unchanged: every note is there for the read that comes.
"""

import threading
from types import SimpleNamespace

from aamio import runtime as runtime_module
from aamio.runtime import Runtime


def runtime_with_clock(monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(runtime_module, "time", SimpleNamespace(time=lambda: 1797000000, monotonic=lambda: clock.now))
    runtime = object.__new__(Runtime)
    runtime.lock = threading.RLock()
    lines = []
    runtime.log = lines.append
    return runtime, lines, clock


def test_the_same_trouble_is_logged_once_and_again_after_ten_minutes_with_how_many_times(monkeypatch):
    runtime, lines, clock = runtime_with_clock(monkeypatch)
    for _ in range(5):
        runtime._note_trouble("inbox", "rotation_failed", "the inbox could not be opened again")
        clock.now += 2
    assert lines == ["inbox: the inbox could not be opened again"]
    assert [note["state"] for note in runtime.attention_taken()] == ["rotation_failed"], "attention still says it"

    clock.now += 600
    runtime._note_trouble("inbox", "rotation_failed", "the inbox could not be opened again")
    assert lines[1:] == ["inbox: the inbox could not be opened again (and 4 more time(s) since it was last logged)"]


def test_other_words_or_another_kind_of_trouble_are_logged_at_once(monkeypatch):
    runtime, lines, clock = runtime_with_clock(monkeypatch)
    runtime._note_trouble("inbox", "rotation_failed", "no response")
    runtime._note_trouble("inbox", "rotation_failed", "no response")
    runtime._note_trouble("inbox", "unreachable", "no response")
    runtime._note_trouble("inbox", "rotation_failed", "503 busy")
    runtime._note_trouble("inbox", "rotation_failed", "no response")
    assert lines == ["inbox: no response", "inbox: no response", "inbox: 503 busy", "inbox: no response"]

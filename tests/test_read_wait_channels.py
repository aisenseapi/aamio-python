"""A read that waits on several channels: every one is waited on at once, and a reply on any of them ends the wait.

From 17 December 2026. Before, only the first channel that answered, usually the inbox, waited, and a reply on a private
thread came at the end of the inbox's wait. Now each channel is held by a thread of its own in short waits for one
message, the first one that has something ends the wait, and every channel is then asked again with no wait through the
read's own path. The service double here holds a read as aamio does: until a message past the cursor is there, or the
wait is up.
"""

import threading
import time

import pytest

from aamio.runtime import Runtime
from test_conversation_trace import pair


class Held:
    """The fake service's reads, held as aamio holds them, with every read written down and the ones held counted."""

    def __init__(self, runtime, early=None, fail=None):
        self.real = runtime.client.read
        self.lock = threading.Lock()
        self.asked = []
        self.open = 0
        self.early = early or set()  # addresses the service answers at once, with a note, as when it is full
        self.fail = fail or set()  # addresses whose waits fail on the way
        runtime.client.read = self.read

    def read(self, w, read_key, after, wait, **limits):
        with self.lock:
            self.asked.append((w, wait, limits.get("limit")))
            self.open += 1
        try:
            if wait and w in self.fail:
                raise OSError("the network went away")
            if wait and w in self.early:
                return 200, {"exists": True, "messages": [], "next": after, "waited": 0,
                             "note": "The service is holding as many waits as it can; ask again shortly."}
            started = time.monotonic()
            until = started + wait
            while True:
                status, data = self.real(w, read_key, after, 0, **limits)
                if data.get("messages") or time.monotonic() >= until:
                    break
                time.sleep(0.02)
            if wait:
                data = dict(data, waited=int(time.monotonic() - started))
            return status, data
        finally:
            with self.lock:
                self.open -= 1

    def waits(self, w=None):
        return [entry for entry in self.asked if entry[1] and (w is None or entry[0] == w)]


def with_private():
    service, a, b = pair()
    private = b.open_channel_with("a", 120)
    a.peers[private["w"]] = b.keys.public
    return a, b, private["w"]


def later(seconds, *steps):
    """Each step run after the seconds have passed, in the background, as a partner writing during the wait."""
    def run():
        time.sleep(seconds)
        for step in steps:
            step()
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


def texts(entries):
    return [entry["body"].get("text") for entry in entries]


def let_go(held, most, before):
    """Whether every wait held for this read was let go within most seconds, and no waking thread started since before
    is left."""
    until = time.monotonic() + most
    while time.monotonic() < until:
        mine = [t for t in threading.enumerate() if t.name == "aamio-wake" and t not in before and t.is_alive()]
        if held.open == 0 and not mine:
            return True
        time.sleep(0.05)
    return False


def test_a_reply_on_a_private_thread_ends_the_wait_at_once_and_the_other_waits_are_let_go():
    a, b, private = with_private()
    held = Held(b)
    before = set(threading.enumerate())
    later(0.5, lambda: a.send(private, "on the private thread", None))

    started = time.monotonic()
    got = b.read(wait=20)
    took = time.monotonic() - started

    assert texts(got) == ["on the private thread"]
    assert took < 5, took
    inbox = b.channels["inbox"].w
    assert held.waits(inbox) and held.waits(private), held.asked
    assert all(seconds <= Runtime.WAKE_STEP and limit == 1 for _, seconds, limit in held.waits()), held.asked
    # The inbox's wait is let go within one short wait, here and at the service, and its thread with it.
    assert let_go(held, Runtime.WAKE_STEP + 1, before), (held.open, held.asked)


def test_two_replies_close_together_on_two_channels_are_both_handed_over_and_neither_twice():
    """Passes on 0.7.21 as well, which asked the other channels when the inbox's wait ended: it guards that waking
    every channel at once loses nothing and hands nothing over twice."""
    a, b, private = with_private()
    Held(b)
    inbox = b.channels["inbox"].w
    writer = later(0.5, lambda: a.send(inbox, "on the inbox", None), lambda: a.send(private, "on the private thread", None))

    first = b.read(wait=20)
    # The second write can come after the read that woke has asked that channel: it is then the next read's.
    writer.join(10)
    second = b.read(wait=0)

    assert first, "the read that woke hands over what it found"
    assert sorted(texts(first) + texts(second)) == ["on the inbox", "on the private thread"], (texts(first), texts(second))


def test_with_one_channel_the_read_waits_on_it_as_before():
    """Passes on 0.7.21 as well: it guards that a read with one channel is not changed."""
    service, a, b = pair()
    held = Held(b)
    inbox = b.channels["inbox"].w
    later(0.3, lambda: a.send(inbox, "on the inbox", None))

    got = b.read(wait=3)

    assert texts(got) == ["on the inbox"]
    assert held.asked[0][:2] == (inbox, 0) and held.asked[1][:2] == (inbox, 3), held.asked
    assert all(limit != 1 for _, _, limit in held.asked), "one channel is read through its wait, not woken"


def test_with_nothing_coming_the_read_ends_with_its_wait_and_asks_every_channel_once_more():
    a, b, private = with_private()
    held = Held(b)
    inbox = b.channels["inbox"].w

    started = time.monotonic()
    got = b.read(wait=2)
    took = time.monotonic() - started

    assert got == []
    assert 1.5 <= took < 5, took
    assert held.asked[-2:] == [(inbox, 0, 50), (private, 0, 50)], held.asked


def test_a_channel_the_service_answers_early_with_a_note_is_asked_again_after_a_pause_and_never_in_a_loop():
    a, b, private = with_private()
    held = Held(b, early={private})

    got = b.read(wait=3)

    assert got == []
    # Asked again after a pause of up to two seconds, not hundreds of times in three seconds.
    assert 1 <= len(held.waits(private)) <= 3, held.waits(private)


def test_a_channel_whose_wait_fails_does_not_keep_the_other_from_waking_the_read():
    a, b, private = with_private()
    held = Held(b, fail={private})
    inbox = b.channels["inbox"].w
    later(0.5, lambda: a.send(inbox, "on the inbox", None))

    started = time.monotonic()
    got = b.read(wait=20)

    assert texts(got) == ["on the inbox"]
    assert time.monotonic() - started < 5
    assert held.waits(private), "the failing channel was waited on, and stopped waking the read"


def test_a_service_that_does_not_hold_reads_does_not_make_the_read_wait_or_spin():
    """The double in most tests answers at once and says nothing of a wait: each channel stops waking, and the read
    goes on, as before, rather than asking again and again until its time is up."""
    a, b, private = with_private()
    asked = []
    real = b.client.read
    b.client.read = lambda w, read_key, after, wait, **limits: (asked.append((w, wait)), real(w, read_key, after, wait, **limits))[1]

    started = time.monotonic()
    assert b.read(wait=20) == []

    assert time.monotonic() - started < 2
    assert len([entry for entry in asked if entry[1]]) == 2, asked


@pytest.mark.parametrize("reply_on", ["inbox", "private"])
def test_after_a_read_that_woke_the_next_read_starts_from_the_cursor_the_first_one_left(reply_on):
    """Passes on 0.7.21 as well: it guards that the cursors move as before when a read is woken."""
    a, b, private = with_private()
    held = Held(b)
    target = b.channels["inbox"].w if reply_on == "inbox" else private
    later(0.3, lambda: a.send(target, "one", None))
    assert texts(b.read(wait=10)) == ["one"]

    later(0.3, lambda: a.send(target, "two", None))
    assert texts(b.read(wait=10)) == ["two"], held.asked

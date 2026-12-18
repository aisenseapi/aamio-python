"""A read that waits on several channels: every one is waited on at once, and a reply on any of them ends the wait.

From 17 December 2026. Before, only the first channel that answered, usually the inbox, waited, and a reply on a private
thread came at the end of the inbox's wait. Now each channel is held by a thread of its own in short waits for one
message, the first one that has something ends the wait, and every channel is then asked again with no wait through the
read's own path. The service double here holds a read as aamio does: until a message past the cursor is there, or the
wait is up.
"""

import collections
import json
import threading
import time

import pytest

from aamio.client import AamioClient
from aamio.runtime import Runtime
from test_conversation_trace import pair


class Held:
    """The fake service's reads, held and handed over as aamio holds and hands them over, every read written down."""

    def __init__(self, runtime, early=None, fail=None, hidden=None):
        self.real = runtime.client.read
        self.lock = threading.Lock()
        self.asked = []
        self.open = 0
        self.early = early or set()  # addresses the service answers at once, with a note, as when it is full
        self.fail = fail or set()  # addresses whose waits fail on the way
        # Addresses whose messages show only from the first wait on them, as if they were written during it.
        self.hidden = set(hidden or ())
        self.wake_budgets = []  # the byte budget each waiting read asked with
        self.found = collections.Counter()  # reads of an address that found a message past the cursor
        runtime.client.read = self.read

    def answer(self, w, read_key, after, limits):
        """One look at the thread, as the service answers: whole messages within the count and the byte budget, and
        the rest said with more, and too_large when not even the first fits (func_aamio_thread.php)."""
        status, data = self.real(w, read_key, after, 0, **limits)
        if w in self.hidden:
            return status, dict(data, messages=[], next=after)
        messages = data.get("messages") or []
        if messages:
            with self.lock:
                self.found[w] += 1
        count, budget = limits.get("limit"), limits.get("max_bytes")
        page, used = [], 0
        for message in messages:
            size = len(json.dumps(message, separators=(",", ":")).encode("utf-8"))
            if (count is not None and len(page) >= count) or (budget is not None and used + size > budget):
                break
            page.append(message)
            used += size
        if len(page) == len(messages):
            return status, data
        out = dict(data, messages=page, next=page[-1]["seq"] if page else after, more=True)
        if not page:
            out["too_large"] = {"seq": messages[0]["seq"], "bytes": len(json.dumps(messages[0], separators=(",", ":")).encode("utf-8"))}
        return status, out

    def read(self, w, read_key, after, wait, **limits):
        with self.lock:
            self.asked.append((w, wait, limits.get("limit")))
            if wait:
                self.wake_budgets.append(limits.get("max_bytes"))
                self.hidden.discard(w)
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
                status, data = self.answer(w, read_key, after, limits)
                # Ready as the service is ready: as soon as anything is past the cursor, a message too large for the
                # budget as well, which then comes back as more and too_large (func_aamio_thread.php).
                if any(data.get(field) for field in ("messages", "more", "too_large", "reset")) or time.monotonic() >= until:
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


class IdleTransport:
    """A transport bound and running that never has anything to hand over."""

    def start(self, **kwargs):
        pass

    def carry(self):
        return self

    def pending(self):
        return []

    def entries(self, skip):
        return []

    _wait = staticmethod(Runtime._plain_wait)


class Older(AamioClient):
    """A client someone subclassed before 0.7.22, whose read keeps the signature it had then, without timeout. Every other
    name goes to the fake service's client."""

    def __init__(self, inner, holding):
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_holding", holding)

    def __getattribute__(self, name):
        if name in ("read", "__class__", "__dict__"):
            return object.__getattribute__(self, name)
        return getattr(object.__getattribute__(self, "_inner"), name)

    def read(self, w, read_key, after=0, wait=0, limit=None, max_bytes=None):
        limits = {name: value for name, value in (("limit", limit), ("max_bytes", max_bytes)) if value is not None}
        return object.__getattribute__(self, "_holding")(w, read_key, after, wait, **limits)


class StuckTransport(IdleTransport):
    """A transport bound and running that holds one message this read cannot hand over, as one whose contact could not be
    written down: it stays in the home, read after read."""

    def pending(self):
        return [("stuck", None, 0, 0, b"")]

    def entries(self, skip):
        return [] if "stuck" in skip else [{"mark": "stuck", "channel": "lan", "from_key": "k"}]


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


def once_waiting(held, addresses, *steps):
    """Each step run in the background once the read waits on every one of the addresses, a moment after, as a partner
    writing during the wait. A write timed in seconds alone came before the read had begun to wait when the machine was
    busy, the first look took it, and a check of the waits failed though nothing was wrong."""
    def run():
        until = time.monotonic() + 15
        while time.monotonic() < until and not all(held.waits(w) for w in addresses):
            time.sleep(0.01)
        time.sleep(0.2)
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
    once_waiting(held, [b.channels["inbox"].w, private], lambda: a.send(private, "on the private thread", None))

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
    once_waiting(held, [inbox], lambda: a.send(inbox, "on the inbox", None))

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
    once_waiting(held, [inbox, private], lambda: a.send(inbox, "on the inbox", None))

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


@pytest.mark.parametrize("transport", [False, True], ids=["without a transport", "with a transport"])
def test_two_messages_that_fit_the_budget_only_one_at_a_time_come_in_two_reads(transport):
    """The byte budget is the channel's for the whole read: a channel asked when the wait was woken is not asked again
    with a budget of its own (the independent check of 18 December 2026)."""
    a, b, private = with_private()
    if transport:
        b._carried_service = lambda: IdleTransport()
    a.send(private, "A" * 1800, None)
    a.send(private, "B" * 1800, None)
    held = Held(b, hidden={private})

    first = b.read(wait=5, max_bytes=4096)
    second = b.read(wait=0, max_bytes=4096)

    assert texts(first) == ["A" * 1800] and texts(second) == ["B" * 1800], (len(first), len(second))
    assert held.wake_budgets and all(budget == 4096 for budget in held.wake_budgets), held.wake_budgets


@pytest.mark.parametrize("transport", [False, True], ids=["without a transport", "with a transport"])
def test_a_message_too_large_for_the_budget_is_said_once_and_not_asked_for_again_and_again(transport):
    """A message larger than the budget wakes the read, which says it in attention and returns: it is not asked for
    again and again with the same cursor until the wait is up, and a larger budget then takes it once."""
    a, b, private = with_private()
    if transport:
        b._carried_service = lambda: IdleTransport()
    a.send(private, "X" * 2400, None)
    held = Held(b, hidden={private})

    started = time.monotonic()
    assert b.read(wait=3, max_bytes=1024) == []
    took = time.monotonic() - started

    assert took < 2, took
    assert held.found[private] <= 3, held.found
    # The waking reads asked within the budget too, so the message was never sent whole to a read that cannot take it.
    assert held.wake_budgets and all(budget == 1024 for budget in held.wake_budgets), held.wake_budgets
    assert any(note["state"] == "too_large" and note["w"] == private for note in b.attention_taken())
    assert texts(b.read(wait=0, max_bytes=8192)) == ["X" * 2400]
    assert b.read(wait=0, max_bytes=8192) == []


def test_with_a_transport_a_wait_no_channel_woke_asks_every_channel_once_at_its_end_the_first_as_well():
    a, b, private = with_private()
    b._carried_service = lambda: IdleTransport()
    held = Held(b)
    inbox = b.channels["inbox"].w

    assert b.read(wait=2) == []

    last_wait = max(index for index, entry in enumerate(held.asked) if entry[1])
    after = held.asked[last_wait + 1:]
    assert sorted(entry[0] for entry in after) == sorted([inbox, private]) and all(entry[1] == 0 for entry in after), held.asked


def test_without_a_transport_a_read_on_several_channels_waits_no_longer_than_one_channel_would():
    """The client holds one channel's wait to 25 seconds, and a read on several channels now waits no longer: a wait of
    120 over MCP waited 120 seconds with two channels and 25 with one. Here the most is two seconds, so the check is
    short. Fails on the first candidate of 0.7.22, which waited the twenty seconds asked for."""
    a, b, private = with_private()
    held = Held(b)
    b.READ_WAIT_MOST = 2
    inbox = b.channels["inbox"].w

    started = time.monotonic()
    got = b.read(wait=20)
    took = time.monotonic() - started

    assert got == []
    assert 1.5 <= took < 5, took
    assert held.asked[-2:] == [(inbox, 0, 50), (private, 0, 50)], held.asked


def test_a_client_someone_subclassed_with_the_older_read_still_waits_and_is_woken():
    """Its waking reads are asked as poll asks it, without a timeout. Fails on the first candidate of 0.7.22, which gave
    every AamioClient one: each waking read raised TypeError at once, and the read came back at once and empty."""
    a, b, private = with_private()
    held = Held(b)
    b.client = Older(b.client, held.read)
    once_waiting(held, [private], lambda: a.send(private, "on the private thread", None))

    started = time.monotonic()
    got = b.read(wait=20)
    took = time.monotonic() - started

    assert texts(got) == ["on the private thread"]
    assert 0.15 <= took < 5, took
    assert held.waits(private), held.asked


def test_when_no_waking_thread_can_be_started_the_read_still_waits_out_its_time(monkeypatch):
    """A wait with no watchers used to end at once, and a caller that reads in a loop went round without waiting. Fails
    on the first candidate of 0.7.22."""
    a, b, private = with_private()
    held = Held(b)
    inbox = b.channels["inbox"].w

    class NoRoom(threading.Thread):
        def start(self):
            if self.name == "aamio-wake":
                raise RuntimeError("can't start new thread")
            super().start()

    monkeypatch.setattr(threading, "Thread", NoRoom)
    started = time.monotonic()
    got = b.read(wait=2)
    took = time.monotonic() - started

    assert got == []
    assert 1.5 <= took < 5, took
    assert held.asked[-2:] == [(inbox, 0, 50), (private, 0, 50)], held.asked


@pytest.mark.parametrize("several", [False, True], ids=["one channel", "several channels"])
def test_a_message_over_a_transport_that_cannot_be_handed_over_does_not_make_the_read_go_round(several):
    """It waits in the home, and only something new wakes the read. Here the service fails every wait at once as well:
    the read waits out its time and asks each channel a few times, not hundreds. Fails on 0.7.21 and on the first
    candidates of 0.7.22, which went round without waiting."""
    if several:
        a, b, private = with_private()
        failing = {b.channels["inbox"].w, private}
    else:
        service, a, b = pair()
        failing = {b.channels["inbox"].w}
    b._carried_service = lambda: StuckTransport()
    b._carried_ready = lambda entries: []
    held = Held(b, fail=failing)

    started = time.monotonic()
    assert b.read(wait=3) == []
    took = time.monotonic() - started

    assert took >= 2.5, took
    assert len(held.waits()) <= 6, len(held.waits())


def test_with_one_channel_and_a_transport_a_message_too_large_for_the_budget_is_said_once_and_the_read_returns():
    """As with several channels: said in attention once, and not asked for again and again with the same cursor until the
    wait is up. Fails on 0.7.21 and on the first candidates of 0.7.22."""
    service, a, b = pair()
    b._carried_service = lambda: IdleTransport()
    inbox = b.channels["inbox"].w
    a.send(inbox, "X" * 2400, None)
    held = Held(b, hidden={inbox})

    started = time.monotonic()
    assert b.read(wait=3, max_bytes=1024) == []
    took = time.monotonic() - started

    assert took < 2, took
    assert held.found[inbox] <= 3, held.found
    assert any(note["state"] == "too_large" and note["w"] == inbox for note in b.attention_taken())
    assert texts(b.read(wait=0, max_bytes=8192)) == ["X" * 2400]

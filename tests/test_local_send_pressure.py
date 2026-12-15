"""Single-attempt transport regression tests with real sealed envelopes and a controllable medium."""
from types import SimpleNamespace

import pytest
from aamio import carry, carry_state
from aamio.carrier import Carrier
from aamio.crypto import Keys
from aamio.transport_host import TransportFailed

EPOCH = 1_800_111_222
SENDER = Keys(bytes(reversed(range(32))))
PEER = Keys(bytes(reversed(range(32, 64))))
PROFILE = carry_state.profile(mode="sealed")


class Medium:
    name = "limited"
    properties = {"max_frame_up": 80, "max_frame_down": 80}

    def __init__(self):
        self.available = 0
        self.frames = []
        self.events = []
        self.used = set()
        self.after_send = lambda: None
        self.busy = False

    def poll(self, timeout):
        events, self.events = self.events, []
        return events

    def room(self):
        return self.available

    def waiting_for_room(self, active):
        self.busy = active

    def check_time(self):
        pass

    def send(self, frame, to):
        if not self.available:
            return None
        self.available -= 1
        self.frames.append(frame)
        self.after_send()
        return len(self.frames)

    def status(self, frame_id):
        return "sent" if frame_id in self.used else "pending"


@pytest.fixture
def rig(tmp_path):
    path = str(tmp_path / "out.json")
    a, b = carry_state.CarryState(SENDER, path), carry_state.CarryState(PEER)
    session, ask = a.ask(PEER.public_raw, PROFILE, 0)
    _, challenge, _ = b.deliver(ask, [SENDER.public_raw], PROFILE, 0, EPOCH)
    _, opening, _ = a.deliver(challenge, [PEER.public_raw], PROFILE, 0, EPOCH)
    assert b.deliver(opening, [SENDER.public_raw], PROFILE, 0, EPOCH)[0] == "accepted"
    r = SimpleNamespace(wall=EPOCH + 0.125, mono=0.125, session=session, peer=b)

    def reopen():
        return Carrier(carry_state.CarryState(SENDER, path), Medium(), PROFILE, [PEER.public_raw],
                       clock=lambda: r.mono, wall=lambda: r.wall)

    r.reopen, r.tx = reopen, reopen()
    return r


def enqueue(rig, data=b"value", seconds=10):
    options = {} if seconds is None else {"local_send_until": EPOCH + seconds}
    return rig.tx.send(PEER.public_raw, rig.session, data, **options)


def advance(rig, seconds):
    rig.wall += seconds
    rig.mono += seconds


def deliver(rig, frames):
    data = carry.reassemble(frames)
    ok, receipt, got = rig.peer.deliver(data, [SENDER.public_raw], PROFILE, rig.mono, int(rig.wall))
    assert ok == "accepted" and receipt
    return receipt


def feed(tx, receipt):
    tx.process.events = [("received", "here", frame) for frame in carry.split(receipt, 80)]
    tx.pump(0)


def test_expiry_behind_waiting_regular_message(rig):
    tx = rig.tx
    first = enqueue(rig, b"ordinary", None)
    sample = enqueue(rig, seconds=0)
    tx.pump(0)
    advance(rig, 1)
    tx.pump(0)
    assert tx.process.busy and not tx.process.frames
    assert tx.outcome(first) == "waiting"
    assert tx.outcome(sample) == "unknown"
    assert tx.state.durable["outbox"][sample]["envelope"] is None
    assert len(tx.queue) == 1


def test_blocked_head_does_not_hide_an_observed_expiry(rig):
    tx = rig.tx
    head = enqueue(rig, b"ordinary", None)
    expected = bytes.fromhex(tx.state.durable["outbox"][head]["envelope"])
    sample = enqueue(rig, b"expired", 20)
    tx.pump(0)
    rig.wall += 22
    tx.pump(0)  # no room when the UTC deadline passes
    rig.wall -= 22
    rig.mono += 1
    tx.process.available = 100
    tx.pump(0)
    assert tx.process.frames == carry.split(expected, 80)
    assert tx.outcome(sample) == "unknown"


def test_partial_single_attempt_waits_for_remaining_credit(rig):
    tx = rig.tx
    tx.process.available = 1
    key = enqueue(rig, b"many frames" * 30)
    tx.pump(0)
    assert len(tx.process.frames) == 1 and tx.process.busy
    advance(rig, 3)  # the ordinary retry timer has expired, but the deadline has not
    tx.pump(0)
    assert tx.outcome(key) == "waiting"
    advance(rig, 1.9)
    tx.process.available = 100
    tx.pump(0)
    advance(rig, 0.2)  # the full response timer starts with the last frame
    tx.pump(0)
    assert tx.outcome(key) == "waiting"
    receipt = deliver(rig, tx.process.frames)
    feed(tx, receipt)
    assert rig.reopen().confirmed(key)


@pytest.mark.parametrize("count", [1, 2, 3])
def test_expiry_while_the_transport_takes_a_frame(rig, count):
    tx = rig.tx
    tx.process.available = 100
    key = enqueue(rig, b"fragmented" * 60, seconds=0)

    def spend():
        if len(tx.process.frames) == count:
            advance(rig, 1)

    tx.process.after_send = spend
    tx.pump(0)
    assert len(tx.process.frames) == count
    assert not tx.handed_over(key) and not tx.process.busy
    assert tx.outcome(key) == "unknown"
    restarted = rig.reopen()
    restarted.process.available = 100
    restarted.pump(0)
    assert not restarted.process.frames


@pytest.mark.parametrize("count", [1, 3])
def test_medium_failure_before_complete_handoff_does_not_replay(rig, count):
    tx = rig.tx
    key = enqueue(rig, b"many frames" * 30, seconds=90)
    tx.process.available = 100

    def disconnected():
        if len(tx.process.frames) == count:
            raise TransportFailed("disconnected")

    tx.process.after_send = disconnected
    with pytest.raises(TransportFailed):
        tx.pump(0)
    for _ in range(2):
        advance(rig, 1)
        restarted = rig.reopen()
        restarted.process.available = 100
        restarted.pump(0)
        assert not restarted.process.frames
        assert restarted.outcome(key) == "unknown" and not restarted.handed_over(key)


@pytest.mark.parametrize("late", [False, True])
def test_handoff_is_not_confirmation_after_restart(rig, late):
    tx = rig.tx
    key = enqueue(rig, seconds=1)
    tx.process.available = 100
    tx.pump(0)
    assert not tx.handed_over(key)
    tx.process.used.update(range(1, len(tx.process.frames) + 1))
    assert tx.handed_over(key) and not tx.confirmed(key)
    receipt = deliver(rig, tx.process.frames)
    advance(rig, 4)
    tx.pump(0)
    assert tx.outcome(key) == "unknown"
    reopened = rig.reopen()
    reopened.process.available = 100
    reopened.pump(0)
    assert not reopened.handed_over(key) and not reopened.process.frames
    if late:
        feed(reopened, receipt)
    assert rig.reopen().outcome(key) == ("confirmed" if late else "unknown")


def test_credit_is_withdrawn_between_poll_and_send(rig):
    tx = rig.tx
    key = enqueue(rig, seconds=0)
    tx.process.available = 1
    tx.process.send = lambda *a, **kw: None
    tx.pump(0)
    assert tx.process.busy and not tx.process.frames
    advance(rig, 1)
    tx.pump(0)
    assert not tx.process.frames and not tx.process.busy and tx.outcome(key) == "unknown"

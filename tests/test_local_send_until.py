"""B6. Real sealed messages and durable outbox. Only time and the device are virtual."""
from types import SimpleNamespace

import pytest
from aamio import carry, carry_state
from aamio.carrier import Carrier
from aamio.crypto import Keys
from aamio.errors import CodedValueError
from aamio.runtime import Runtime


A, B = Keys(bytes(range(32))), Keys(bytes(range(32, 64)))
NOW = 1_800_000_000
PROFILE = carry_state.profile(mode="sealed")


class Device:
    name = "test"

    def __init__(self, size):
        self.properties = {"max_frame_up": size, "max_frame_down": size}
        self.frames = []
        self.available = 100

    def room(self):
        return self.available

    def poll(self, timeout):
        return []

    def check_time(self):
        pass

    def waiting_for_room(self, value):
        pass

    def send(self, frame, to):
        self.frames.append(frame)
        self.available -= 1
        return len(self.frames)


@pytest.fixture
def pair(tmp_path):
    clock = SimpleNamespace(wall=NOW, mono=0.0)
    path = str(tmp_path / "out.json")
    a, b = carry_state.CarryState(A, path), carry_state.CarryState(B)
    session, ask = a.ask(B.public_raw, PROFILE, 0)
    _, challenge, _ = b.deliver(ask, [A.public_raw], PROFILE, 0, NOW)
    _, opening, _ = a.deliver(challenge, [B.public_raw], PROFILE, 0, NOW)
    assert b.deliver(opening, [A.public_raw], PROFILE, 0, NOW)[0] == "accepted"

    def reopen(size=4096):
        return Carrier(carry_state.CarryState(A, path), Device(size), PROFILE, [B.public_raw],
                       clock=lambda: clock.mono, wall=lambda: clock.wall)
    return clock, session, b, reopen


@pytest.mark.parametrize("elapsed", [1, 314])
@pytest.mark.parametrize("flushed", [False, True])
def test_restart_cannot_offer_a_second_attempt(pair, elapsed, flushed):
    clock, session, _, reopen = pair
    before = reopen()
    key = before.send(B.public_raw, session, b"level", local_send_until=NOW+300)
    if flushed:
        before.pump(0)
    assert len(before.process.frames) == int(flushed)
    entry = before.state.durable["outbox"][key]
    assert (entry["tries"], entry["most"]) == (1, 1)
    clock.mono, clock.wall = elapsed, NOW + elapsed
    after = reopen()
    after.pump(0)
    assert after.process.frames == []
    assert after.state.outcome(key) == "unknown"
    assert reopen().state.unconfirmed() == []


def test_unmodified_traffic_still_resumes_only_its_own_bytes(pair):
    clock, session, _, reopen = pair
    before = reopen()
    first = before.send(B.public_raw, session, b"ordinary")
    second = before.send(B.public_raw, session, b"sample", local_send_until=NOW+300)
    old = bytes.fromhex(before.state.durable["outbox"][first]["envelope"])
    clock.mono, clock.wall = 314, NOW + 314
    after = reopen()
    after.pump(0)
    assert carry.reassemble(after.process.frames) == old
    assert after.state.outcome(first) == "waiting"
    assert after.state.outcome(second) == "unknown"


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("wall,mono", [(NOW+301, 1), (NOW-20, 301)])
def test_expiry_between_frames_or_waiting_for_room(pair, partial, wall, mono):
    clock, session, _, reopen = pair
    sender = reopen(64)
    sender.process.available = int(partial)
    key = sender.send(B.public_raw, session, b"sample", local_send_until=NOW+300)
    sender.pump(0)
    assert sender.queue
    clock.wall, clock.mono = wall, mono
    sender.process.available = 100
    sender.pump(0)
    assert len(sender.process.frames) == int(partial)
    assert not sender.queue and sender.state.outcome(key) == "unknown"


def test_last_second_and_late_receipt(pair):
    clock, session, receiver, reopen = pair
    sender = reopen()
    key = sender.send(B.public_raw, session, b"sample", local_send_until=NOW)
    sender.pump(0)
    envelope = carry.reassemble(sender.process.frames)
    assert carry.read(envelope, B, [A.public_raw], receiver._binding_for).deadline == 0
    _, receipt, _ = receiver.deliver(envelope, [A.public_raw], PROFILE, 0, NOW)
    clock.mono, clock.wall = 314, NOW + 314
    sender.pump(0)
    assert sender.state.outcome(key) == "unknown"
    assert len(sender.process.frames) == 1
    after = reopen()
    assert after.state.deliver(receipt, [B.public_raw], PROFILE, 314, clock.wall)[0] == "accepted"
    assert reopen().state.outcome(key) == "confirmed"


def test_a_reservation_that_cannot_be_written_sends_nothing(pair, tmp_path):
    """The one try is written before a frame is queued: when that write fails, the send is carry_storage_failed, no
    frame goes out then or after a restart, and the state read again holds no such message."""
    clock, session, _, reopen = pair
    sender = reopen()
    (tmp_path / "out.json.tmp").mkdir()
    with pytest.raises(carry.CarryRefused) as caught:
        sender.send(B.public_raw, session, b"sample", local_send_until=NOW+300)
    assert caught.value.code == "carry_storage_failed"
    assert not sender.queue and sender.process.frames == []
    (tmp_path / "out.json.tmp").rmdir()
    clock.mono, clock.wall = 1, NOW + 1
    after = reopen()
    after.pump(0)
    assert after.process.frames == [] and not after.state.durable["outbox"]


def test_expiry_before_reservation(pair):
    _, session, _, reopen = pair
    sender = reopen()
    with pytest.raises(carry.CarryRefused) as caught:
        sender.send(B.public_raw, session, b"sample", local_send_until=NOW-1)
    assert caught.value.code == "carry_local_expired"
    assert not reopen().state.durable["outbox"]


@pytest.mark.parametrize("value", [True, 0, 5.5, "5", 2**32, NOW+10])
def test_invalid_argument_or_unbound_partner_does_not_send(value):
    fake = SimpleNamespace(_bound_partner=lambda to: None)
    with pytest.raises(CodedValueError) as caught:
        Runtime.send(fake, "nobody", "sample", local_send_until=value)
    assert caught.value.error_code == ("transport_unbound" if value == NOW+10 else "invalid_arguments")

"""Receipts of kind 3 and 4, and a new session when the last is young, through the carrier.

Contract 3, A7.1 and A7.2, decided 28 November 2026. In the field a device that
had started again refused messages in a session it had forgotten, and the
sender went on in it for about four minutes over LoRa. Now the receiver answers
such a message with a receipt of kind 4, and one in a session that expired for
good with one of kind 3; the sender closes its own session at the first of
them, gives up what waited in it as the kind says, and tells the user once.
And an ask from a partner whose last session is young is taken as a restart
there, so the next message goes in a new session.
"""

from aamio import carry, carry_state
from aamio.carrier import Carrier
from aamio.carry_state import CarryState
from aamio.crypto import Keys

A, B, C = Keys(bytes(range(32))), Keys(bytes(range(32, 64))), Keys(bytes(range(64, 96)))
NOW = 1_794_700_000
PROFILE = carry_state.profile(mode="sealed")
YOUNG = PROFILE["lifetime"] - PROFILE["challenge_window"]
NAMES = {A.public_raw: "alice", B.public_raw: "bob", C.public_raw: "carol"}


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Medium:
    """What a carrier asks of its transport, with frames handed to it as if they had been heard. Nothing goes out."""

    name = "stub"
    properties = {"max_frame_up": 4096, "max_frame_down": 4096}

    def __init__(self):
        self.heard = []

    def poll(self, timeout=0.0):
        heard, self.heard = self.heard, []
        return [("received", "there", frame) for frame in heard]

    def room(self):
        return 0

    def check_time(self):
        pass

    def waiting_for_room(self, waiting):
        pass


class Side:
    """One home's state with a carrier on a stub medium, and what the carrier said."""

    def __init__(self, keys, known, clock, profile=PROFILE):
        self.keys, self.clock = keys, clock
        self.state = CarryState(keys)
        self.medium, self.lines, self.notes, self.attention = Medium(), [], [], []
        self.carrier = Carrier(self.state, self.medium, profile, [pk.public_raw for pk in known], clock=clock, wall=lambda: NOW,
                               log=self.lines.append, note=self.notes.append, name_of=lambda pk: NAMES.get(pk, pk.hex()[:8]),
                               attention=lambda state, text: self.attention.append((state, text)))

    def hear(self, envelope):
        self.medium.heard.extend(carry.split(envelope, Medium.properties["max_frame_up"]))
        self.carrier.pump(timeout=0)

    def queued(self):
        """The envelopes waiting in the queue, whole, with where each goes, in order."""
        return [(carry.reassemble(item[0]), item[1]) for item in self.carrier.queue]


def opened_at(alice, clock, profile=PROFILE):
    """alice's carrier asked bob for a session and took bob's challenge: bob's state and the session."""
    bob = CarryState(B)
    session = alice.carrier.open(B.public_raw)
    ask = alice.queued()[-1][0]
    _, challenge, _ = bob.deliver(ask, [A.public_raw], profile, 0.0, NOW)
    alice.hear(challenge)
    assert alice.carrier.usable_session(B.public_raw, YOUNG) == session
    return bob, session


def kind_of(envelope):
    return carry.read(envelope, B, [A.public_raw]).kind


def test_a_device_that_forgot_the_session_answers_with_kind_4_and_the_sender_stops_at_once():
    clock = Clock()
    alice = Side(A, [B], clock)
    bob, session = opened_at(alice, clock)
    first = alice.carrier.send(B.public_raw, session, b"en")
    second = alice.carrier.send(B.public_raw, session, b"to")
    sent = [envelope for envelope, _ in alice.queued()][-2:]

    # bob started again with nothing kept, as a device with its sessions in memory: a new state, and a carrier on it.
    forgot = Side(B, [A], Clock())
    forgot.hear(sent[1])
    assert forgot.carrier.refused == ["carry_session_unknown"]
    answers = forgot.queued()
    assert len(answers) == 1 and answers[0][1] == "there", "the receipt goes back where the frame came from"
    reading = carry.read(answers[0][0], A, [B.public_raw])
    assert reading.content == carry.receipt_body(carry.SESSION_UNKNOWN, session, 2, sent[1])
    assert any(line.endswith("carry_session_unknown, answered with a receipt of kind 4 1") for line in forgot.lines), forgot.lines
    forgot.hear(sent[1])
    assert len(forgot.queued()) == 1, "a copy within 10 seconds gets none"

    alice.hear(answers[0][0])

    assert alice.state.outcome(first) == "unknown" and alice.state.outcome(second) == "unknown", "neither is sent again"
    assert alice.carrier.messages == {}
    assert alice.carrier.usable_session(B.public_raw, YOUNG) is None, "the next message asks for a new session"
    assert not alice.state.sendable(B.public_raw, session)
    assert len(alice.notes) == 1 and "bob did not know the session" in alice.notes[0] and "1 other message that waited in the session" in alice.notes[0], alice.notes
    alice.hear(answers[0][0])
    assert len(alice.notes) == 1, "the same receipt again is not said again"
    # A late receipt of kind 1 for the first still confirms it, and opens nothing.
    alice.hear(bob.deliver(sent[0], [A.public_raw], PROFILE, 1.0, NOW)[1])
    assert alice.state.outcome(first) == "confirmed" and alice.carrier.usable_session(B.public_raw, YOUNG) is None


def test_a_stranger_with_alices_hint_gets_bob_to_answer_and_alice_takes_nothing_from_it():
    readable = carry_state.profile(mode="readable")
    clock = Clock()
    alice = Side(A, [B], clock, profile=readable)
    _bob, session = opened_at(alice, clock, profile=readable)
    alice.carrier.send(B.public_raw, session, b"en")

    forged = bytearray(carry.write(C, B.public_raw, carry.READABLE, carry.MESSAGE, carry.BOUND, bytes(8), 1, 0, b"hei", binding=bytes(16)))
    forged[11:15] = carry.hint(A.public_raw)
    try:
        CarryState(B).deliver(bytes(forged), [A.public_raw], readable, 0.0, NOW)
    except carry.CarryRefused as refused:
        assert refused.code == "carry_session_unknown" and refused.reading is None, "the sender could not be verified"
        assert [pk for pk, _ in refused.answers] == [A.public_raw]
        answer = refused.answers[0][1]
    else:
        raise AssertionError("taken")

    alice.hear(answer)

    assert alice.carrier.refused == ["carry_receipt_unknown"], "the hash matches nothing in alice's outbox"
    assert alice.carrier.usable_session(B.public_raw, YOUNG) == session and alice.notes == []


def test_kind_3_closes_the_session_and_the_others_that_wait_each_get_their_own_answer():
    clock = Clock()
    alice = Side(A, [B], clock)
    bob, session = opened_at(alice, clock)
    # bob takes the open alice queued, and the first message, then starts again and loses the anchor.
    opens = [envelope for envelope, _ in alice.queued() if kind_of(envelope) == carry.OPEN]
    assert bob.deliver(opens[0], [A.public_raw], PROFILE, 0.0, NOW)[0] == "accepted"
    first = alice.carrier.send(B.public_raw, session, b"en")
    second = alice.carrier.send(B.public_raw, session, b"to")
    sent = [envelope for envelope, _ in alice.queued()][-2:]
    assert bob.deliver(sent[0], [A.public_raw], PROFILE, 1.0, NOW)[0] == "accepted"
    bob.restart()
    try:
        bob.deliver(sent[1], [A.public_raw], PROFILE, 0.0, NOW)
    except carry.CarryRefused as refused:
        assert refused.code == "carry_session_expired"
        answer = refused.answers[0][1]
    else:
        raise AssertionError("taken after the restart")

    alice.hear(answer)

    assert alice.state.outcome(second) == "unknown"
    assert alice.state.outcome(first) == "waiting", "kind 3 is about its own message: the first may have been stored before the restart"
    assert first in alice.carrier.messages and second not in alice.carrier.messages
    assert alice.carrier.usable_session(B.public_raw, YOUNG) is None
    assert len(alice.notes) == 1 and "bob did not store %s" % second in alice.notes[0] and "new message" in alice.notes[0], alice.notes
    # The copy of the first that goes again gets its receipt of kind 1: it was stored before the restart.
    result, receipt, _ = bob.deliver(sent[0], [A.public_raw], PROFILE, 1.0, NOW)
    assert result == "duplicate"
    alice.hear(receipt)
    assert alice.state.outcome(first) == "confirmed"


def test_an_ask_from_a_partner_whose_last_session_is_young_moves_the_next_message_to_a_new_session():
    clock = Clock()
    alice = Side(A, [B], clock)
    bob, session = opened_at(alice, clock)

    # Two asks from bob before any of its sessions is open: a double ask, not a restart (finding 10).
    _first_ask_session, first_ask = bob.ask(A.public_raw, PROFILE, 0.0)
    alice.hear(first_ask)
    alice.hear(bob.ask(A.public_raw, PROFILE, 0.0)[1])
    assert alice.carrier.usable_session(B.public_raw, YOUNG) == session
    # bob opens the first.
    challenge = [envelope for envelope, _ in alice.queued() if kind_of(envelope) == carry.CHALLENGE][0]
    _, bob_open, _ = bob.deliver(challenge, [A.public_raw], PROFILE, 1.0, NOW)
    alice.hear(bob_open)
    # An ask that is refused counts for nothing: the first again is a session id in use.
    alice.hear(first_ask)
    assert alice.carrier.refused[-1] == "carry_session_in_use"
    assert alice.carrier.usable_session(B.public_raw, YOUNG) == session

    # bob starts again, 40 seconds on, with nothing kept, and asks for a new session.
    clock.now += 40
    alice.hear(CarryState(B).ask(A.public_raw, PROFILE, 0.0)[1])

    assert alice.carrier.usable_session(B.public_raw, YOUNG) is None, "the next message to bob goes in a new session"
    said = [line for line in alice.lines if "taken as a restart" in line]
    assert len(said) == 1 and "bob asked for a new session 40 s after opening one" in said[0], alice.lines
    assert alice.notes == [] and alice.attention == [], "a guess goes to the log only"
    assert alice.state.sendable(B.public_raw, session), "the session is not closed: what waits in it may still go"


def test_an_ask_when_the_last_session_is_old_is_the_ordinary_one():
    """This guards behaviour that is not to change, so it passes on 0.7.3 too: an ask after L - W is no restart."""
    clock = Clock()
    alice = Side(A, [B], clock)
    bob, session = opened_at(alice, clock)
    _, ask = bob.ask(A.public_raw, PROFILE, 0.0)
    alice.hear(ask)
    challenge = [envelope for envelope, _ in alice.queued() if kind_of(envelope) == carry.CHALLENGE][0]
    alice.hear(bob.deliver(challenge, [A.public_raw], PROFILE, 1.0, NOW)[1])

    clock.now += YOUNG
    alice.hear(bob.ask(A.public_raw, PROFILE, YOUNG)[1])

    assert not [line for line in alice.lines if "taken as a restart" in line], alice.lines


def _two_young_sessions(alice, clock):
    """alice asked bob for two sessions, a second apart, and bob took both opens: bob's state, the older and the newer."""
    bob = CarryState(B)

    def open_one():
        session = alice.carrier.open(B.public_raw)
        _, challenge, _ = bob.deliver(alice.queued()[-1][0], [A.public_raw], PROFILE, clock(), NOW)
        alice.hear(challenge)
        assert bob.deliver(alice.queued()[-1][0], [A.public_raw], PROFILE, clock(), NOW)[0] == "accepted"
        return session

    older = open_one()
    clock.now += 1
    return bob, older, open_one()


def test_a_receipt_of_kind_3_or_4_for_the_newest_of_two_young_sessions_leaves_neither_for_the_next_message():
    """The review of 28 November 2026: the session a receipt of kind 3 or 4 closed was taken out of those answered, and
    the next message went in the one answered before it, as young, where it was lost the same way. Now the newest decides:
    closed, the next message asks for a new session. A late negative receipt for the older one leaves the newer in use."""
    for kind in (carry.NOT_STORED, carry.SESSION_UNKNOWN):
        for newest in (True, False):
            clock = Clock()
            alice = Side(A, [B], clock)
            bob, older, newer = _two_young_sessions(alice, clock)
            target = newer if newest else older
            key = alice.carrier.send(B.public_raw, target, b"test")
            wire = alice.queued()[-1][0]
            if kind == carry.NOT_STORED:
                bob.restart()
            else:
                bob = CarryState(B)
            try:
                bob.deliver(wire, [A.public_raw], PROFILE, clock(), NOW)
            except carry.CarryRefused as refused:
                answer = refused.answers[0][1]
            assert carry.read(answer, A, [B.public_raw]).content[0] == kind
            alice.hear(answer)
            assert alice.state.outcome(key) == "unknown"
            assert alice.carrier.usable_session(B.public_raw, YOUNG) == (None if newest else newer), (kind, newest)
            assert alice.carrier.ended_by(key) == ("not_stored" if kind == carry.NOT_STORED else "session_unknown")


def test_a_late_receipt_of_kind_4_for_a_message_confirmed_before_keeps_it_confirmed_in_what_the_user_hears():
    """The review of 28 November 2026: kind 4 after kind 1 for the same message said its outcome was unknown, while the
    outbox kept it confirmed. Now the note says it stays confirmed, and counts the others that waited and are over."""
    clock = Clock()
    alice = Side(A, [B], clock)
    bob, session = opened_at(alice, clock)
    opens = [envelope for envelope, _ in alice.queued() if kind_of(envelope) == carry.OPEN]
    assert bob.deliver(opens[0], [A.public_raw], PROFILE, 0.0, NOW)[0] == "accepted"
    first = alice.carrier.send(B.public_raw, session, b"en")
    second = alice.carrier.send(B.public_raw, session, b"to")
    sent = [envelope for envelope, _ in alice.queued()][-2:]
    _, receipt, _ = bob.deliver(sent[0], [A.public_raw], PROFILE, 1.0, NOW)
    alice.hear(receipt)
    assert alice.state.outcome(first) == "confirmed"
    try:
        CarryState(B).deliver(sent[0], [A.public_raw], PROFILE, 0.0, NOW)
    except carry.CarryRefused as refused:
        alice.hear(refused.answers[0][1])
    assert alice.state.outcome(first) == "confirmed" and alice.state.outcome(second) == "unknown"
    assert len(alice.notes) == 1, alice.notes
    said = alice.notes[0]
    assert "%s was confirmed before and stays confirmed" % first in said and "1 other message that waited in the session" in said, said
    assert alice.carrier.ended_by(first) is None and alice.carrier.ended_by(second) == "session_unknown_other"

"""What a carrier refuses is said where the user sees it, and answered over the medium only as A7.1 says.

Contract 3, A7: refusals stay with the receiver, and are logged and shown
there. Until 22 November 2026 every refusal went into a list that only tests
read, and the user heard nothing, also of a message refused because the session
it came in had expired with a restart, so that it was not stored (A6.8). A
refusal from a verified sender is now said once for each partner, session and
code, one in an expired session goes to attention, and what was turned away
before a sender was known is counted and said at most once a minute, since
anyone in range can send it.

From 28 November 2026 two refusals are answered (A7.1): a message in a session
that expired for good gets a receipt of kind 3, not stored, and one in a session
not known here a receipt of kind 4. The sender takes them, closes its own
session, and the user there hears what became of what waited in it.
"""

from aamio import carry, carry_state
from aamio.carrier import REFUSALS_KEPT, Carrier
from aamio.carry_state import CarryState
from aamio.crypto import Keys
from aamio.runtime import Runtime

A, B, C = Keys(bytes(range(32))), Keys(bytes(range(32, 64))), Keys(bytes(range(64, 96)))
NOW = 1_794_700_000
PROFILE = carry_state.profile(mode="sealed")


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
        return [("received", None, frame) for frame in heard]

    def room(self):
        return 0

    def check_time(self):
        pass

    def waiting_for_room(self, waiting):
        pass


def receiver(state, clock):
    lines, notes, medium = [], [], Medium()
    carrier = Carrier(state, medium, PROFILE, [A.public_raw], clock=clock, wall=lambda: NOW, log=lines.append,
                      name_of=lambda pk: "alice" if pk == A.public_raw else pk.hex()[:8],
                      attention=lambda state, text: notes.append((state, text)))
    return carrier, medium, lines, notes


def hear(carrier, medium, envelope):
    medium.heard.extend(carry.split(envelope, Medium.properties["max_frame_up"]))
    carrier.pump(timeout=0)


def asked_and_challenged():
    """A has asked B for a session and has B's challenge: the open it answers with, and A's state."""
    a, b = CarryState(A), CarryState(B)
    session, ask = a.ask(B.public_raw, PROFILE, 0.0)
    _, challenge, _ = b.deliver(ask, [A.public_raw], PROFILE, 0.0, NOW)
    _, opening, _ = a.deliver(challenge, [B.public_raw], PROFILE, 0.0, NOW)
    return a, b, session, opening


def queued(carrier):
    """The envelopes waiting in the carrier's queue, whole, in order."""
    return [carry.reassemble(item[0]) for item in carrier.queue]


def test_a_message_in_a_session_that_expired_with_a_restart_goes_to_attention_once_and_is_answered_not_stored():
    a, b, session, opening = asked_and_challenged()
    assert b.deliver(opening, [A.public_raw], PROFILE, 0.0, NOW)[0] == "accepted"
    b.restart()
    carrier, medium, lines, notes = receiver(b, Clock())
    envelope = a.send(B.public_raw, session, b"hei", PROFILE)

    hear(carrier, medium, envelope)

    assert carrier.refused == ["carry_session_expired"]
    assert [state for state, _ in notes] == ["session_expired"], notes
    said = notes[0][1]
    assert "alice" in said and "not stored" in said and "sent again" in said and "A6.8" in said and "queued to go back" in said, said
    assert carrier.inbox == [], "nothing was taken"
    answers = queued(carrier)
    assert len(answers) == 1, "a receipt of kind 3 goes back, and nothing else"
    reading = carry.read(answers[0], A, [B.public_raw])
    assert (reading.kind, reading.content) == (carry.RECEIPT, carry.receipt_body(carry.NOT_STORED, session, 1, envelope))

    hear(carrier, medium, envelope)
    second = a.send(B.public_raw, session, b"igjen", PROFILE)
    hear(carrier, medium, second)

    assert carrier.refused == ["carry_session_expired"] * 3
    assert len(notes) == 1, "a copy, and another message in the same session, are not said again: %s" % notes
    answers = queued(carrier)
    assert answers[1] == answers[0], "every copy gets the same receipt of kind 3, byte for byte (A7)"
    assert carry.read(answers[2], A, [B.public_raw]).content == carry.receipt_body(carry.NOT_STORED, session, 2, second)

    # At the sender: the message is over, its outcome unknown on disk, and the session takes nothing new.
    key = carry_state.mark(B.public_raw, session, 1)
    assert a.deliver(answers[0], [B.public_raw], PROFILE, 1.0, NOW)[0] == "accepted"
    assert a.outcome(key) == "unknown" and a.outcome(carry_state.mark(B.public_raw, session, 2)) == "waiting"
    assert not a.sendable(B.public_raw, session)
    assert a.deliver(answers[0], [B.public_raw], PROFILE, 2.0, NOW)[0] == "accepted", "the same receipt again changes nothing"


def test_a_profile_shorter_now_refuses_and_answers_nothing_since_the_same_bytes_may_be_taken_later():
    """Only the two final reasons get kind 3 (A6.6 point 4): a profile set back takes the same bytes again."""
    a, b, session, opening = asked_and_challenged()
    assert b.deliver(opening, [A.public_raw], PROFILE, 0.0, NOW)[0] == "accepted"
    shorter = carry_state.profile(mode="sealed", lifetime=100)
    envelope = a.send(B.public_raw, session, b"hei", PROFILE)

    try:
        b.deliver(envelope, [A.public_raw], shorter, 200.0, NOW)
    except carry.CarryRefused as refused:
        assert refused.code == "carry_session_expired" and list(refused.answers) == []
    else:
        raise AssertionError("taken under the shorter profile")
    assert b.deliver(envelope, [A.public_raw], PROFILE, 201.0, NOW)[0] == "accepted", "set back, the same bytes are taken"

    try:
        b.deliver(a.send(B.public_raw, session, b"sent", PROFILE), [A.public_raw], PROFILE, 601.0, NOW)
    except carry.CarryRefused as refused:
        assert refused.code == "carry_session_expired" and [pk for pk, _ in refused.answers] == [A.public_raw], "past its own lifetime: kind 3"
    else:
        raise AssertionError("taken past the session's own lifetime")


def test_another_refusal_from_a_known_partner_is_logged_once_with_its_kind_and_code():
    _a, b, _session, opening = asked_and_challenged()
    b.restart()  # the challenge that waited goes with the restart (A6.8), so the open matches nothing
    carrier, medium, lines, notes = receiver(b, Clock())

    hear(carrier, medium, opening)
    hear(carrier, medium, opening)

    assert carrier.refused == ["carry_nonce_unknown"] * 2
    said = [line for line in lines if "carry_nonce_unknown" in line]
    assert len(said) == 1, lines
    assert "an open from alice" in said[0] and "nothing went back over the medium" in said[0] and "transport stub" in said[0], said
    assert notes == [] and carrier.queue == []


def test_operator_can_compare_an_unverified_hint_without_naming_or_answering_a_stranger():
    stranger, clock = CarryState(C), Clock()
    carrier, medium, lines, notes = receiver(CarryState(B), clock)
    carrier.log_sender_hints = True
    for _ in range(5):
        hear(carrier, medium, stranger.ask(B.public_raw, PROFILE, 0.0)[1])
    hint = carry.hint(C.public_raw).hex()
    said = [line for line in lines if "carry_unknown_sender" in line]
    assert len(said) == 1 and "last unverified sender hint " + hint in said[0]
    assert C.public not in said[0] and "alice" not in said[0]
    clock.now += 61
    carrier.pump(timeout=0)
    assert carrier.last_unverified_hint is None and notes == [] and carrier.queue == []


def test_what_was_turned_away_before_a_sender_was_known_is_counted_and_said_at_most_once_a_minute():
    stranger, clock = CarryState(C), Clock()
    carrier, medium, lines, notes = receiver(CarryState(B), clock)

    def said():
        return [line for line in lines if "before a sender was known" in line]

    hear(carrier, medium, stranger.ask(B.public_raw, PROFILE, 0.0)[1])
    assert said() == ["transport stub: turned away before a sender was known, said at most once a minute: carry_unknown_sender 1"], lines

    for _ in range(3):
        hear(carrier, medium, stranger.ask(B.public_raw, PROFILE, 0.0)[1])
    medium.heard.append(b"x")
    carrier.pump(timeout=0)
    assert len(said()) == 1, "within the minute they are counted, not said: %s" % lines

    clock.now += 61
    carrier.pump(timeout=0)

    assert said()[-1] == "transport stub: turned away before a sender was known, said at most once a minute: carry_unknown_sender 3, frame_bad_length 1"
    carrier.pump(timeout=0)
    assert len(said()) == 2, "nothing new, nothing said"
    assert notes == [] and carrier.queue == [] and "alice" not in " ".join(lines)


def test_the_list_of_refusal_codes_keeps_only_the_newest():
    carrier, medium, lines, _ = receiver(CarryState(B), Clock())
    medium.heard.extend([b"x"] * (REFUSALS_KEPT + 5))

    carrier.pump(timeout=0)

    assert carrier.refused == ["frame_bad_length"] * REFUSALS_KEPT, "a long aamio serve kept every code for as long as it ran"
    assert len([line for line in lines if "before a sender was known" in line]) == 1


def opened(sender, b):
    """sender has asked b for a session, answered b's challenge, and b has taken the open: the session."""
    known = [A.public_raw, C.public_raw]
    session, ask = sender.ask(B.public_raw, PROFILE, 0.0)
    _, challenge, _ = b.deliver(ask, known, PROFILE, 0.0, NOW)
    _, opening, _ = sender.deliver(challenge, [B.public_raw], PROFILE, 0.0, NOW)
    assert b.deliver(opening, known, PROFILE, 0.0, NOW)[0] == "accepted"
    return session


def test_a_refusal_said_again_keeps_what_another_partner_said_unread(tmp_path):
    """alice, then carol, then alice in her other session: alice's text waited there already, and it replaced what waited,
    so carol's was gone before anyone read it (the review of 23 November 2026). Through the coupling the transport
    service gives its carriers, into the runtime's attention, where a read takes it once."""
    a, c, b = CarryState(A), CarryState(C), CarryState(B)
    first, second, carols = opened(a, b), opened(a, b), opened(c, b)
    b.restart()
    runtime = Runtime(home=str(tmp_path / "b"), host="http://127.0.0.1:9")
    try:
        runtime.partner_add("alice", A.public)
        runtime.partner_add("carol", C.public)
        service, medium, lines = runtime.transport_service(), Medium(), []
        runtime.log = lines.append
        carrier = Carrier(b, medium, PROFILE, [A.public_raw, C.public_raw], clock=Clock(), wall=lambda: NOW, log=lines.append,
                          name_of=service._name_of, attention=lambda state, text: service._attention("stub", state, text))

        hear(carrier, medium, a.send(B.public_raw, first, b"1", PROFILE))
        hear(carrier, medium, c.send(B.public_raw, carols, b"2", PROFILE))
        hear(carrier, medium, a.send(B.public_raw, second, b"3", PROFILE))

        assert carrier.refused == ["carry_session_expired"] * 3
        taken = runtime.attention_taken()
        assert [(note["channel"], note["state"]) for note in taken] == [("stub", "session_expired")], taken
        said = taken[0]["what"]
        assert said.count("a message from alice") == 1 and said.count("a message from carol") == 1, said
        assert lines[-1].startswith("transport stub: a message from alice") and "carol" not in lines[-1], "the third is in the log: %s" % lines
        assert runtime.attention_taken() == [], "read once, and then gone"

        third = opened(a, b)
        b.restart()
        hear(carrier, medium, a.send(B.public_raw, third, b"4", PROFILE))
        again = runtime.attention_taken()
        assert len(again) == 1 and "a message from alice" in again[0]["what"] and "carol" not in again[0]["what"], again
    finally:
        runtime.close()

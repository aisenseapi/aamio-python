"""aamio-ollama's message contract (programs/ollama, protocol.py): what the model may get, and how an answer is fitted.

Who asks is checked before what is asked, and only the question's text ever reaches the model. An answer is cut
between characters, so its UTF-8 stays whole, and its size is counted as JSON counts it.
"""

import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio.crypto import Keys
from aamio_ollama import protocol

A = Keys(bytes(range(32))).public
B = Keys(bytes(range(32, 64))).public
SHA = "ab" * 32
RID = "0123456789abcdef0123456789abcdef"


def entry(**changes):
    body = changes.pop("body", {"from": "12345678", "text": "Hva betyr E12? E12 = lav spenning.", "data": protocol.ask_data(RID)})
    message = {"from_key": A, "verified": True, "known_contact": True, "encrypted": True, "sha256": SHA, "via": "lan", "body": body}
    message.update(changes)
    return message


def test_an_ask_from_an_allowed_partner_sealed_and_verified_is_taken():
    ask, why = protocol.parse_ask(entry(), {A}, 4096)
    assert why is None
    assert ask == protocol.Ask(A, RID, SHA, "Hva betyr E12? E12 = lav spenning.", protocol.question_sha("Hva betyr E12? E12 = lav spenning."), "lan")


@pytest.mark.parametrize("changes, why", [
    ({"from_key": B}, "not_allowed"),
    ({"from_key": None}, "not_allowed"),
    ({"verified": False}, "not_verified"),
    ({"verified": "true"}, "not_verified"),
    ({"known_contact": False}, "not_a_partner"),
    ({"encrypted": False}, "not_sealed"),
    ({"replay": True}, "replay"),
    ({"replay_unknown": True}, "replay"),
    ({"body": {"text": "bare tekst"}}, "not_an_ask"),
    ({"body": "not a body"}, "not_an_ask"),
    ({"body": {"text": "q", "auto": "replied", "data": protocol.ask_data(RID)}}, "automatic"),
    ({"body": {"text": "q", "data": dict(protocol.ask_data(RID), auto="replied")}}, "automatic"),
    ({"body": {"text": "q", "data": {"ollama": {"v": 2, "kind": "ask", "id": RID}}}}, "unknown_version"),
    ({"body": {"text": "q", "data": {"ollama": {"v": "1", "kind": "ask", "id": RID}}}}, "unknown_version"),
    ({"body": {"text": "q", "data": {"ollama": {"v": True, "kind": "ask", "id": RID}}}}, "unknown_version"),
    ({"body": {"text": "q", "data": {"ollama": {"v": 1, "kind": "answer", "id": RID}}}}, "not_an_ask"),
    ({"body": {"text": "q", "data": {"ollama": {"v": 1, "kind": "ask", "id": RID.upper()}}}}, "bad_id"),
    ({"body": {"text": "q", "data": {"ollama": {"v": 1, "kind": "ask", "id": RID[:16]}}}}, "bad_id"),
    ({"sha256": "nope"}, "bad_hash"),
    ({"body": {"text": "   \n", "data": protocol.ask_data(RID)}}, "empty"),
    ({"body": {"data": protocol.ask_data(RID)}}, "empty"),
    ({"body": {"text": "\ud800", "data": protocol.ask_data(RID)}}, "bad_text"),
    ({"body": {"text": "x" * 4097, "data": protocol.ask_data(RID)}}, "too_large"),
], ids=lambda value: value if isinstance(value, str) else None)
def test_what_the_model_may_not_get_is_refused_with_its_reason(changes, why):
    assert protocol.parse_ask(entry(**changes), {A}, 4096) == (None, why)


def test_an_empty_mark_or_no_is_no_mark_and_the_size_limit_is_in_utf8_bytes():
    for mark in ("", "no", None):
        body = {"text": "q", "auto": mark, "data": protocol.ask_data(RID)}
        assert protocol.parse_ask(entry(body=body), {A}, 4096)[1] is None
    # The euro sign is three bytes: 1366 of them are 4098 bytes in 1366 characters.
    assert protocol.parse_ask(entry(body={"text": "€" * 1366, "data": protocol.ask_data(RID)}), {A}, 4096)[1] == "too_large"
    assert protocol.parse_ask(entry(body={"text": "€" * 1365, "data": protocol.ask_data(RID)}), {A}, 4096)[1] is None


def test_a_reply_is_taken_only_from_the_partner_and_only_under_the_questions_id():
    reply = {"from_key": B, "verified": True, "sha256": SHA, "via": "lan",
             "body": {"text": "Fire.", "re": "cd" * 32, "data": protocol.reply_data(RID)}}
    assert protocol.parse_reply(reply, B, RID) == {"id": RID, "kind": "answer", "code": None, "text": "Fire.", "re": "cd" * 32, "sha256": SHA, "via": "lan"}
    assert protocol.parse_reply(reply, A, RID) is None, "another key"
    assert protocol.parse_reply(reply, B, "f" * 32) is None, "another question"
    assert protocol.parse_reply(dict(reply, verified=False), B, RID) is None
    error = dict(reply, body={"text": "down", "data": protocol.reply_data(RID, "error", "unreachable")})
    assert protocol.parse_reply(error, B, RID)["code"] == "unreachable"
    asked = dict(reply, body={"text": "q", "data": protocol.ask_data(RID)})
    assert protocol.parse_reply(asked, B, RID) is None, "an ask is no answer"


def test_a_reply_is_marked_as_sent_by_a_program_and_an_ask_is_not():
    assert protocol.is_automatic({"text": "a", "data": protocol.reply_data(RID)})
    assert not protocol.is_automatic({"text": "q", "data": protocol.ask_data(RID)})
    assert protocol.reply_data(RID, "error", "timeout")["ollama"] == {"v": 1, "kind": "error", "id": RID, "code": "timeout"}
    assert protocol.ID.fullmatch(protocol.new_id()) and protocol.new_id() != protocol.new_id()


@pytest.mark.parametrize("text", ["Fire.", "linje en\nlinje to\n\"sitat\"", "blåbær og øl " * 40, "\U0001f600 smil " * 50, "\\" * 300])
@pytest.mark.parametrize("room", [16, 40, 101, 300, 5000])
def test_a_text_is_fitted_to_its_room_as_json_counts_it_and_stays_whole(text, room):
    fitted, cut = protocol.fit(text, room)
    assert protocol.json_size(fitted) <= room
    assert fitted.encode("utf-8").decode("utf-8") == fitted
    assert cut == (protocol.json_size(text) > room)
    if cut:
        assert fitted.endswith(protocol.CUT) and text.startswith(fitted[:-1].rstrip())
    else:
        assert fitted == text
    body = json.dumps({"text": fitted}, ensure_ascii=False)
    assert json.loads(body)["text"] == fitted


def test_a_line_break_counts_two_bytes_as_json_writes_it():
    assert protocol.json_size("a\nb") == 4 and len("a\nb".encode("utf-8")) == 3
    assert protocol.fit("x" * 10, 2) == ("", True), "no room even for the mark"


# ------------------------------------------------------------------ the open mode: an ask through the door

import hashlib

ME = Keys(bytes(range(64, 96)))
ASKER = Keys(bytes(range(96, 128)))
REPLY = "abcdefghijklmnopqrst"
QUESTION = "Hva betyr E12? E12 = lav spenning."


def at_the_door(inside, sender=ASKER, to=ME, **changes):
    """One message as AamioClient.read hands it over: sealed to this partner, its signature found to hold. changes are
    fields of the message itself, as a body that is no envelope."""
    envelope = sender.seal(to.public, inside if isinstance(inside, bytes) else json.dumps(inside).encode("utf-8"))
    message = {"seq": 1, "from": sender.public, "verified": True, "sha256": hashlib.sha256(envelope.encode("utf-8")).hexdigest(), "body": envelope}
    message.update(changes)
    return message


def opened(message):
    return protocol.parse_open(message, ME.open, ME.public, 4096)


def test_a_sealed_ask_from_a_key_nobody_listed_is_taken_with_the_address_its_answer_goes_to():
    message = at_the_door({"text": QUESTION, "reply_to": REPLY, "data": protocol.ask_data(RID)})
    ask, why = opened(message)
    assert why is None
    assert ask == protocol.Ask(ASKER.public, RID, message["sha256"], QUESTION, protocol.question_sha(QUESTION), "door", REPLY)


def test_a_sealed_message_with_a_text_and_no_id_is_a_question_under_the_start_of_its_envelope_s_hash():
    message = at_the_door({"text": QUESTION, "reply_to": REPLY, "re": "cd" * 32})
    ask, why = opened(message)
    assert why is None and ask.request_id == message["sha256"][:32] and protocol.ID.fullmatch(ask.request_id) and ask.reply_to == REPLY
    # The same envelope again is the same question, and another envelope with the same words is another.
    assert opened(dict(message))[0].request_id == ask.request_id
    assert opened(at_the_door({"text": QUESTION, "reply_to": REPLY}))[0].request_id != ask.request_id


GOOD = {"text": QUESTION, "reply_to": REPLY, "data": protocol.ask_data(RID)}


@pytest.mark.parametrize("message, why", [
    ("not a message", "not_a_message"),
    (at_the_door(GOOD, verified=False), "not_verified"),
    (at_the_door(GOOD, **{"from": None}), "not_verified"),
    (at_the_door(GOOD, **{"from": "not a key"}), "not_verified"),
    (at_the_door(GOOD, sender=ME), "own_key"),
    (at_the_door(GOOD, sha256=None), "bad_hash"),
    (at_the_door(GOOD, body=json.dumps(GOOD)), "not_sealed"),
    (at_the_door(GOOD, body=None), "not_sealed"),
    (at_the_door(GOOD, to=Keys(bytes(range(128, 160)))), "not_opened"),
    (at_the_door(b"no JSON in here"), "not_opened"),
    (at_the_door(["a", "list"]), "not_an_ask"),
    (at_the_door(dict(GOOD, auto="replied")), "automatic"),
    (at_the_door(dict(GOOD, data=dict(protocol.ask_data(RID), auto="generated"))), "automatic"),
    (at_the_door({"text": QUESTION, "data": protocol.ask_data(RID)}), "no_reply_to"),
    (at_the_door(dict(GOOD, reply_to="https://example.test/inbox")), "no_reply_to"),
    (at_the_door(dict(GOOD, reply_to=REPLY[:19])), "no_reply_to"),
    (at_the_door(dict(GOOD, reply_to=REPLY.upper())), "no_reply_to"),
    (at_the_door(dict(GOOD, reply_to=["a"])), "no_reply_to"),
    (at_the_door(dict(GOOD, data={"ollama": "ask"})), "not_an_ask"),
    (at_the_door(dict(GOOD, data={"ollama": {"v": 2, "kind": "ask", "id": RID}})), "unknown_version"),
    (at_the_door(dict(GOOD, data={"ollama": {"v": True, "kind": "ask", "id": RID}})), "unknown_version"),
    (at_the_door(dict(GOOD, data={"ollama": {"v": 1, "kind": "answer", "id": RID}})), "not_an_ask"),
    (at_the_door(dict(GOOD, data={"ollama": {"v": 1, "kind": "hello"}})), "not_an_ask"),
    (at_the_door(dict(GOOD, data={"ollama": {"v": 1, "kind": "ask", "id": RID.upper()}})), "bad_id"),
    (at_the_door(dict(GOOD, data={"ollama": {"v": 1, "kind": "ask"}})), "bad_id"),
    (at_the_door(dict(GOOD, text="  ")), "empty"),
    (at_the_door(dict(GOOD, text=7)), "empty"),
    (at_the_door(dict(GOOD, text="x" * 4097)), "too_large"),
])
def test_what_comes_to_the_door_and_is_no_question_is_said_with_why(message, why):
    assert opened(message) == (None, why)


def test_a_message_the_seal_does_not_open_never_reaches_the_opener_s_caller_as_an_error():
    def breaks(sender, envelope):
        raise RuntimeError("the key store is gone")

    assert protocol.parse_open(at_the_door(GOOD), breaks, ME.public, 4096) == (None, "not_opened")


def test_the_greeting_a_poke_gets_is_marked_as_sent_by_a_program_and_is_an_answer_to_no_ask():
    data = protocol.hello_data()
    assert data == {"auto": "replied", "ollama": {"v": 1, "kind": "hello"}}
    assert protocol.is_automatic({"text": "Hello.", "data": data})
    # The one who asks does not take it for the answer to a question.
    greeting = {"from_key": ASKER.public, "verified": True, "body": {"text": "Hello.", "data": data}, "sha256": SHA}
    assert protocol.parse_reply(greeting, ASKER.public, RID) is None

def test_words_from_another_machine_are_shown_without_their_control_characters():
    assert protocol.shown("To\nlinjer\tog tab.\r\nÆøå 日本") == "To\nlinjer\tog tab.\nÆøå 日本"
    assert protocol.shown("\x1b[2J\x1b]0;title\x07 a\rb \x7f \x9b31m \x00 \x80 \xa0") == "?[2J?]0;title? a?b ? ?31m ? ? \xa0"
    assert protocol.shown(None) == "None" and protocol.shown(7) == "7"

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

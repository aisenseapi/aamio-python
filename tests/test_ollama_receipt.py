"""Usage receipts can be checked offline, including when the outer reply is valid but its receipt is not."""

import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from aamio import gate
from aamio.crypto import Keys, thread_signing_input
from aamio_door_fake import FakeService
from aamio_ollama import client, protocol, receipt


BOT = Keys(bytes(range(32)))
ASKER = Keys(bytes(range(32, 64)))
QUESTION = "Kva er to pluss to?"
SHA = protocol.question_sha(QUESTION)
RID = "0123456789abcdef" * 2
USAGE = dict(model="modell:blå", input_tokens=11, output_tokens=2, input_remaining=89, output_remaining=None, at=1_800_000_000)
SIGNED = receipt.issue(BOT, ASKER.public, RID, SHA, USAGE)


def valid(value):
    return receipt.verify(value, BOT.public, ASKER.public, RID, SHA)


def test_signed_vector_survives_json_and_field_order():
    assert SIGNED["signature"] == "mm4dNku2-TixPevA6MDdTFpvbIsecEkXIrzFI8Ut6sN0OvXuXDtpZ5O7p6QpaKWy5GFsBR4a-GJr8ECpapDdAQ"
    assert valid(json.loads(json.dumps(SIGNED, sort_keys=True)))
    assert valid(receipt.issue(BOT, ASKER.public, RID, SHA, dict(USAGE, input_remaining=0, output_remaining=2**53 - 1)))
    assert QUESTION not in json.dumps(SIGNED)


def test_receipt_cannot_be_copied_to_a_different_request_or_partner():
    assert not receipt.verify(SIGNED, ASKER.public, ASKER.public, RID, SHA)
    assert not receipt.verify(SIGNED, BOT.public, BOT.public, RID, SHA)
    assert not receipt.verify(SIGNED, BOT.public, ASKER.public, "1" * 32, SHA)
    assert not receipt.verify(SIGNED, BOT.public, ASKER.public, RID, protocol.question_sha(QUESTION + " "))


def test_changed_amounts_model_time_signature_and_unknown_fields_are_rejected():
    for field, value in dict(model="other", at=1, input_tokens=0, output_tokens=1, input_remaining=100, output_remaining=9,
                             extra=0, signature="A" * 86).items():
        assert not valid(dict(SIGNED, **{field: value}))
    assert not valid({k: v for k, v in SIGNED.items() if k != "input_remaining"})
    for value in (None, 7, [], False, "?", {}, {"signature": "?"}):
        assert not valid(value)
        assert not valid(dict(SIGNED, signature=value))
    assert not valid(dict(SIGNED, signature=SIGNED["signature"][:-1] + "R"))  # non-canonical base64url


@pytest.mark.parametrize("change", [
    {"model": ""}, {"model": "bad\nname"}, {"model": "x\ud800"}, {"model": "ø" * 129},
    {"at": -1}, {"at": False}, {"input_tokens": None}, {"output_tokens": 1.0},
    {"input_remaining": -1}, {"output_remaining": 2**53}, {"extra": 0},
])
def test_reject_invalid_fields_even_with_a_real_signature(change):
    with pytest.raises(ValueError):
        receipt.issue(BOT, ASKER.public, RID, SHA, dict(USAGE, **change))
    body = dict(SIGNED, **change)
    body.pop("signature")
    if change.get("model") != "x\ud800":
        message = "aamio-ollama-usage-v1\n" + json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        body["signature"] = BOT.sign(message)
    else:
        body["signature"] = SIGNED["signature"]
    assert not valid(body)


def test_named_partner_checks_the_receipt_before_returning_an_answer():
    class Terminal:
        keys = ASKER
        sent = 0
        data = protocol.reply_data(RID)

        def partner_by_name(self, name):
            return {"name": name, "key": BOT.public}

        def send(self, key, text, data):
            self.sent += 1
            return {"sha256": "f" * 64}

        def read(self, wait):
            return [{"from_key": BOT.public, "verified": True, "body": {"text": "Fire.", "data": self.data}}]

    rt = Terminal()
    assert "receipt" not in client.ask(rt, "model", QUESTION, RID)
    rt.data["ollama"]["receipt"] = SIGNED
    assert client.ask(rt, "model", QUESTION, RID)["receipt"] == SIGNED
    with pytest.raises(ValueError, match="Do not retry"):
        client.ask(rt, "model", QUESTION + " ", RID)
    rt.data["ollama"]["receipt"] = None
    with pytest.raises(ValueError, match="Do not retry"):
        client.ask(rt, "model", QUESTION, RID)
    rt.data = protocol.reply_data(RID, "error", "unreachable")
    rt.data["ollama"]["receipt"] = SIGNED
    with pytest.raises(ValueError, match="Do not retry"):
        client.ask(rt, "model", QUESTION, RID)
    assert rt.sent == 5


@pytest.mark.parametrize("changed", [False, True])
def test_knock_checks_the_receipt_in_a_signed_sealed_answer_and_still_cleans_up(monkeypatch, changed):
    service = FakeService()
    service.advised = 4
    monkeypatch.setattr(client, "KNOCK_WORK", 4)
    door = service.inbox()
    read = service.read

    def respond(w, read_key, after=0, wait=0):
        poke, = service.posts
        peer = poke["key"]
        if not after:
            body = {"data": protocol.hello_data(), "post": poke["id"], "reply_to": door}
        else:
            message, = service.messages(door)
            question = json.loads(BOT.open(peer, message["body"]))
            assert question["text"] == QUESTION
            usage = receipt.issue(BOT, peer, RID, SHA, USAGE)
            if changed:
                usage["output_tokens"] += 1
            body = {"text": "Fire.", "data": protocol.reply_data(RID), "re": message["sha256"]}
            body["data"]["ollama"]["receipt"] = usage
        sealed = BOT.seal(peer, json.dumps(body).encode("utf-8"))
        signature = BOT.sign(thread_signing_input(w, sealed))
        assert service.post(w, sealed, BOT.public, signature, "application/json", gate.solve(w, BOT.public, sealed, 4))[0] == 201
        return read(w, read_key, after, wait)

    service.read = respond
    if changed:
        with pytest.raises(client.KnockFailed, match="Do not retry"):
            client.knock(BOT.public, QUESTION, request_id=RID, client=service, wait=5)
    else:
        reply = client.knock(BOT.public, QUESTION, request_id=RID, client=service, wait=5)
        assert reply["receipt"]["output_tokens"] == 2
    assert len(service.messages(door)) == len(service.deleted) == len(service.withdrawn) == 1

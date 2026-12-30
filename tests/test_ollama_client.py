"""The Ollama asking client, with a controlled clock and no external calls."""

import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio.crypto import Keys, thread_signing_input
from aamio.errors import CodedRuntimeError
from aamio_door_fake import FakeService
from aamio_ollama import client, protocol

RID = "a" * 32


@pytest.fixture
def terminal():
    partner = {"key": Keys.generate().public, "name": "model"}
    sent = []

    def send(key, text, data):
        sent.append(data)
        return {"sha256": "b" * 64}

    return SimpleNamespace(partner_by_name=lambda name: partner, send=send, sent=sent, read=lambda wait: [])


@pytest.mark.parametrize("public", [True, False])
@pytest.mark.parametrize("question,request_id", [("Hello", ""), ("Hello", "bad"), ("  ", RID)])
def test_invalid_question_or_id_stops_before_sending_or_resolving_an_alias(terminal, monkeypatch, public, question, request_id):
    monkeypatch.setattr(client, "_ask_link", lambda: pytest.fail("looked up alias"))
    if public:
        with pytest.raises(client.KnockFailed, match="empty|32 lowercase"):
            client.knock(client.ASK_ALIAS, question, request_id=request_id)
    else:
        with pytest.raises(ValueError, match="empty|32 lowercase"):
            client.ask(terminal, "model", question, request_id=request_id, wait=0)
        assert not terminal.sent


@pytest.mark.parametrize("from_env", [True, False])
def test_nonpublic_service_rejects_public_alias_without_lookup(monkeypatch, from_env):
    private = "https://private.example"
    monkeypatch.setattr(client, "_ask_link", lambda: pytest.fail("looked up public alias"))
    if from_env:
        monkeypatch.setenv("AAMIO_HOST", private)
    with pytest.raises(client.KnockFailed, match="public service"):
        client.knock(client.ASK_ALIAS + "/", "Hello", host=None if from_env else private, board="https://board.example")


@pytest.mark.parametrize("wait,expected", [(0, [0]), (5, [0]), (10, [0, 5])])
def test_wait_keeps_the_first_send_but_no_repeat_at_the_deadline(terminal, wait, expected):
    now = 0
    at = []

    def read(wait):
        nonlocal now
        now += wait
        return []

    terminal.read = read
    assert client.ask(terminal, "model", "Hello", wait=wait, every=5, clock=lambda: now, log=lambda line: at.append(now)) is None
    assert at == expected and len(terminal.sent) == len(expected)


def test_read_failure_preserves_the_unknown_outcome_and_does_not_send_again(terminal):
    def read(wait):
        if not seen:
            seen.append(True)
            return [{}]
        raise CodedRuntimeError("inbox_unavailable", "private details")

    seen = []
    terminal.read = read
    with pytest.raises(client.ReadFailed) as failed:
        client.ask(terminal, "model", "Hello", request_id=RID)
    assert len(terminal.sent) == 1 and failed.value.other_messages == 1
    assert "private details" not in str(failed.value)


def test_read_counts_other_messages_after_the_answer_too(terminal):
    answer = {"verified": True, "from_key": terminal.partner_by_name("model")["key"],
              "body": {"data": protocol.reply_data(RID), "text": "OK", "re": "b" * 64}}
    terminal.read = lambda wait: [{}, answer, {}]
    reply = client.ask(terminal, "model", "Hello", request_id=RID)
    assert reply["text"] == "OK" and reply["other_messages"] == 2


@pytest.fixture
def bot(monkeypatch):
    """A real sealed greeting and replies, driven by the client's reads, without threads or model calls."""
    service = FakeService()
    key = Keys.generate()
    door = service.inbox()
    service.advised = 0
    monkeypatch.setattr(client, "KNOCK_WORK", 0)
    read = service.read

    def respond(w, read_key, after=0, wait=0):
        poke, = service.posts

        def write(body):
            sealed = key.seal(poke["key"], json.dumps(body).encode("utf-8"))
            assert service.post(w, sealed, key.public, key.sign(thread_signing_input(w, sealed)), "application/json")[0] == 201

        if not after:
            write({"data": protocol.hello_data(), "post": poke["id"], "reply_to": door})
        else:
            message, = service.messages(door)
            write({"data": protocol.reply_data(RID), "text": "Wrong envelope", "re": "0" * 64})
            write({"data": protocol.reply_data(RID), "text": "Right envelope", "re": message["sha256"]})
        return read(w, read_key, after, wait)

    service.read = respond
    return service, key.public, door


def test_public_answer_must_name_the_envelope_it_answers(bot):
    service, key, door = bot
    reply = client.knock(key, "Hello", request_id=RID, client=service)
    assert reply["text"] == "Right envelope" and reply["re"] == service.messages(door)[0]["sha256"]


def test_a_success_status_with_an_unreadable_gate_never_allows_a_write(bot):
    service, key, door = bot
    service.gate_timed = lambda w: (200, None, 60)
    with pytest.raises(client.KnockFailed, match="gate .* could not be read"):
        client.knock(key, "Hello", request_id=RID, client=service, wait=2)
    assert not service.messages(door)


@pytest.mark.parametrize("instance", [True, False])
def test_gate_retry_binds_the_question_to_the_inbox_found_or_requires_an_open_one(bot, monkeypatch, instance):
    service, key, door = bot
    gate = service.gate_timed
    reads = []

    def replaced(w):
        reads.append(w)
        if len(reads) == 1:
            return 503, {}, None
        answer = gate(w)
        if instance:
            service.inboxes[w]["instance"] = service.instance()
            return answer
        service.close(w, 404)
        return tuple(answer)

    service.gate_timed = replaced
    monkeypatch.setattr(client.time, "sleep", lambda seconds: None)
    with pytest.raises(client.KnockFailed, match="gone .*412"):
        client.knock(key, "Hello", request_id=RID, client=service)
    assert reads == [door, door] and not service.messages(door)
    assert not service.posts and len(service.deleted) == 1

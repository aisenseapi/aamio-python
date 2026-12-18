"""Optional thinking mode and token limits, with a local Ollama stand-in and a temporary queue."""

import json
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio.runtime import Runtime
from aamio_ollama import model, protocol
from aamio_ollama.cli import doctor, main
from aamio_ollama.config import ConfigError, load, parse
from aamio_ollama.jobs import Jobs, error_text
from aamio_ollama.worker import Worker
from ollama_fake import FakeOllama


@pytest.fixture
def fake():
    server = FakeOllama(answer="33")
    try:
        yield server
    finally:
        server.close()


def configure(tmp_path, fake, think):
    path = tmp_path / "partner.toml"
    settings = ('home = "partner"\nmodel = "test:1b"\nollama_port = %d\nnum_predict = 256\n'
                'open = true\nhost = "http://127.0.0.1:9"\n' % fake.port)
    if think is not None:
        settings += "think = %s\n" % str(think).lower()
        fake.remote["thinking"] = {"values": [False, True], "default": not think}
    path.write_text(settings, encoding="utf-8")
    return str(path)


def queued_reply(config):
    worker = Worker(config)
    worker.jobs = Jobs(config.jobs_path)
    try:
        text = "14 + 19?"
        question = protocol.Ask("A" * 43, "1" * 32, "ab" * 32, text, protocol.question_sha(text), "lan")
        worker.jobs.take(question, config.max_pending, config.max_pending_per_peer, config.resend_gap)
        assert worker.answer_next()
        return worker.jobs.claim_answer()
    finally:
        worker.jobs.close()


@pytest.mark.parametrize("think", [None, False, True])
def test_operator_choice_goes_from_toml_through_the_queue_to_the_chat_request(tmp_path, fake, think):
    config = load(configure(tmp_path, fake, think))
    assert config.think is think
    reply = queued_reply(config)
    assert (reply["kind"], reply["answer"]) == ("answer", "33")
    assert fake.shows == [{"model": "test:1b"}]
    (request,) = fake.calls
    assert request["options"] == {"num_predict": 256, "temperature": 0.2}
    if think is None:
        assert "think" not in request
    else:
        assert request["think"] is think


def test_doctor_probes_with_the_same_mode_and_checks_support_even_without_a_probe(tmp_path, fake):
    path = configure(tmp_path, fake, False)
    config = load(path)
    Runtime(home=config.home, host=config.host, archive=False).close()
    assert doctor(path, probe=True) == 0
    assert len(fake.calls) == 1 and fake.calls[0]["think"] is False
    fake.remote["thinking"] = {"values": [True]}
    assert doctor(path, probe=False) == 1
    assert doctor(path, probe=True) == 1
    assert len(fake.calls) == 1


def test_run_stops_before_opening_a_home_if_the_requested_mode_is_unsupported(tmp_path, fake, monkeypatch):
    path = configure(tmp_path, fake, False)
    fake.remote["thinking"] = {"values": [True]}
    monkeypatch.setattr(Worker, "open", lambda self: pytest.fail("opened a worker with an unsupported mode"))
    assert main(["run", "--config", path]) == 2
    assert fake.shows == [{"model": "test:1b"}] and not fake.calls
    assert not (tmp_path / "partner").exists()


@pytest.mark.parametrize("invalid", [0, 1, "false", "true", "low", None])
def test_think_requires_a_boolean_if_present(invalid):
    with pytest.raises(ConfigError, match="think"):
        parse({"home": "partner", "model": "test:1b", "think": invalid})


def ask(fake, think):
    return model.chat(fake.port, "test:1b", "", "14 + 19?", 5, 256, 0.2, "30m", think=think)


@pytest.mark.parametrize("advertised, requested", [
    ({}, False),
    ({"thinking": None}, False),
    ({"thinking": {"values": None}}, True),
    ({"thinking": {"values": [True]}}, False),
    ({"thinking": {"values": [False]}}, True),
    ({"thinking": {"values": [0, 1]}}, False),
])
def test_an_unsupported_choice_stops_before_the_question_leaves_the_worker(fake, advertised, requested):
    fake.remote.update(advertised)
    with pytest.raises(model.ModelError) as raised:
        ask(fake, requested)
    assert (raised.value.code, raised.value.retryable) == ("unsupported_think", False)
    assert fake.shows == [{"model": "test:1b"}]
    assert fake.calls == []


def test_replacing_the_model_under_the_same_name_cannot_bypass_the_check(fake):
    fake.remote["thinking"] = {"values": [False, True]}
    assert ask(fake, False) == "33"
    fake.remote["thinking"] = {"values": [True]}
    with pytest.raises(model.ModelError) as raised:
        ask(fake, False)
    assert raised.value.code == "unsupported_think"
    assert len(fake.shows) == 2 and len(fake.calls) == 1


@pytest.mark.parametrize("content", ["The answer is", "  Byene er Kristiansand og\n", ""])
def test_token_limit_queues_the_part_that_came_marked_as_cut_still_an_error_and_never_asked_again(tmp_path, fake, content):
    """The decision of 18 December 2026: the part that came is shown with Avkortet first, the message stays kind error
    with code incomplete, so no agent takes it for a whole answer, and with no text the usual error goes. The model is
    asked once."""
    config = load(configure(tmp_path, fake, False))
    assert config.model_tries > 1
    fake.raw = json.dumps({"done": True, "done_reason": "length",
                           "message": {"role": "assistant", "content": content}}).encode("utf-8")
    reply = queued_reply(config)
    assert (reply["kind"], reply["code"], reply["model_tries"]) == ("error", "incomplete", 1)
    expected = "Avkortet: " + content.strip() if content.strip() else error_text("incomplete")
    assert reply["answer"] == expected and len(fake.calls) == 1


def test_a_cut_answer_with_text_that_is_not_utf8_is_refused_as_invalid_and_not_stored(tmp_path, fake):
    config = load(configure(tmp_path, fake, False))
    fake.raw = json.dumps({"done": True, "done_reason": "length",
                           "message": {"role": "assistant", "content": "bad \ud800"}}).encode("ascii")
    reply = queued_reply(config)
    assert (reply["kind"], reply["code"], reply["model_tries"]) == ("error", "invalid", 1)
    assert "\ud800" not in reply["answer"] and not reply["answer"].startswith("Avkortet")

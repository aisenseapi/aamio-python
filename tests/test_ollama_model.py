"""aamio-ollama's call to Ollama (programs/ollama, model.py), against a stand-in on 127.0.0.1.

Only the question comes from the one who asked; the model, the system message and the options are the operator's.
Every failure has a code, and says whether trying again later can help.
"""

import json
import pathlib
import socket
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio_ollama import model
from ollama_fake import FakeOllama


@pytest.fixture
def fake():
    server = FakeOllama(answer="Fire.\n\nAltså 4, ikke \"fem\".")
    yield server
    server.close()


def call(fake, question="Hva er 2 + 2?", timeout=10, model_name="test:1b"):
    return model.chat(fake.port, model_name, "Svar kort.", question, timeout, 96, 0.2, "30m")


def test_the_answer_comes_back_whole_and_the_request_is_the_operators_but_the_question(fake):
    assert call(fake) == "Fire.\n\nAltså 4, ikke \"fem\"."
    (sent,) = fake.calls
    assert sent == {"model": "test:1b", "stream": False, "keep_alive": "30m",
                    "messages": [{"role": "system", "content": "Svar kort."}, {"role": "user", "content": "Hva er 2 + 2?"}],
                    "options": {"num_predict": 96, "temperature": 0.2}}


def test_without_a_system_message_only_the_question_goes(fake):
    model.chat(fake.port, "test:1b", "", "Hei", 10, 10, 0.0, -1)
    assert fake.calls[0]["messages"] == [{"role": "user", "content": "Hei"}] and fake.calls[0]["keep_alive"] == -1


def test_an_unpaired_surrogate_is_refused_before_storage_and_the_next_answer_works(fake):
    fake.raw = json.dumps({"done": True, "message": {"role": "assistant", "content": "bad \ud800"}}).encode("ascii")
    with pytest.raises(model.ModelError) as raised:
        call(fake)
    assert (raised.value.code, raised.value.retryable) == ("invalid", False)
    fake.raw = json.dumps({"done": True, "message": {"role": "assistant", "content": "Ja \U0001f44d"}}).encode("ascii")
    assert call(fake, "Virker det?") == "Ja \U0001f44d"
    assert len(fake.calls) == 2


def test_an_answer_cut_by_the_length_limit_carries_the_part_that_came(fake):
    fake.raw = json.dumps({"done": True, "done_reason": "length",
                           "message": {"role": "assistant", "content": " Kristiansand, Arendal og "}}).encode("utf-8")
    with pytest.raises(model.ModelError) as raised:
        call(fake)
    assert (raised.value.code, raised.value.retryable, raised.value.partial) == ("incomplete", False, "Kristiansand, Arendal og")
    fake.raw = json.dumps({"done": True, "done_reason": "length", "message": {"role": "assistant", "content": "  "}}).encode("utf-8")
    with pytest.raises(model.ModelError) as raised:
        call(fake)
    assert (raised.value.code, raised.value.retryable, raised.value.partial) == ("incomplete", False, None)


@pytest.mark.parametrize("setup, code, retryable", [
    (lambda f: setattr(f, "status", 503), "http_503", True),
    (lambda f: setattr(f, "status", 429), "http_429", True),
    (lambda f: setattr(f, "status", 400), "http_400", False),
    (lambda f: setattr(f, "done", False), "incomplete", True),
    (lambda f: setattr(f, "answer", "   \n"), "empty", True),
    (lambda f: setattr(f, "raw", b"<html>proxy</html>"), "invalid", True),
    (lambda f: setattr(f, "raw", b"[1, 2]"), "incomplete", True),
    (lambda f: setattr(f, "raw", b'{"message": {"role": "user", "content": "x"}, "done": true}'), "empty", True),
    (lambda f: setattr(f, "raw", b"x" * (model.READ_LIMIT + 1)), "too_large", False),
], ids=["503", "429", "400", "not done", "empty", "not json", "not an object", "not the assistant", "too large"])
def test_each_failure_has_a_code_and_says_whether_again_can_help(fake, setup, code, retryable):
    setup(fake)
    with pytest.raises(model.ModelError) as raised:
        call(fake)
    assert (raised.value.code, raised.value.retryable) == (code, retryable)


def test_where_the_model_runs_is_asked_before_each_question(fake):
    call(fake)
    call(fake)
    assert fake.shows == [{"model": "test:1b"}] * 2 and len(fake.calls) == 2
    assert model.where(fake.port, "test:1b") is None


@pytest.mark.parametrize("setup, code", [
    (lambda f: setattr(f, "remote", {"remote_host": "https://ollama.com:443", "remote_model": "gpt-oss:120b"}), "cloud"),
    (lambda f: setattr(f, "remote", {"remote_model": "gpt-oss:120b"}), "cloud"),
    (lambda f: setattr(f, "remote", {"remote_host": "https://ollama.com:443"}), "cloud"),
    (lambda f: setattr(f, "format", None), "not_local"),
    (lambda f: setattr(f, "format", ""), "not_local"),
    (lambda f: setattr(f, "format", "remote"), "not_local"),
], ids=["host and model", "model alone", "host alone", "no format", "empty format", "unknown format"])
def test_a_model_whose_weights_are_not_here_is_never_asked(fake, setup, code):
    setup(fake)
    with pytest.raises(model.ModelError) as raised:
        call(fake)
    assert (raised.value.code, raised.value.retryable) == (code, False)
    assert fake.calls == [], "the question never reached a model"


def test_an_answer_that_says_it_came_from_the_cloud_is_not_used(fake):
    fake.raw = json.dumps({"model": "test:1b", "remote_host": "https://ollama.com:443", "done": True,
                           "message": {"role": "assistant", "content": "Fire."}}).encode("utf-8")
    with pytest.raises(model.ModelError) as raised:
        call(fake)
    assert (raised.value.code, raised.value.retryable) == ("cloud", False)


def test_a_model_that_is_not_there_is_no_model_and_not_tried_again(fake):
    with pytest.raises(model.ModelError) as raised:
        call(fake, model_name="other:7b")
    assert (raised.value.code, raised.value.retryable) == ("no_model", False)


def test_an_answer_slower_than_the_timeout_is_a_timeout(fake):
    fake.delay = 2.5
    with pytest.raises(model.ModelError) as raised:
        call(fake, timeout=1)
    assert (raised.value.code, raised.value.retryable) == ("timeout", True)


def test_nothing_listening_is_unreachable():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        with pytest.raises(model.ModelError) as raised:
            model.chat(port, "test:1b", "", "Hei", 3, 10, 0.0, "1m")
    assert (raised.value.code, raised.value.retryable) == ("unreachable", True)


def test_the_installed_models_are_listed_by_name(fake):
    fake.models = ["gemma3:1b", "llama3.2:3b"]
    assert model.installed(fake.port) == ["gemma3:1b", "llama3.2:3b"]

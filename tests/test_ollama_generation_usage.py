"""Per-job token counts on local Ollama calls. Selection and language helpers never set the bill."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import threading

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio_ollama import knowledge, model, routing
from aamio_ollama.config import parse
from ollama_fake import FakeOllama


def response(text="Answer", incoming=41, outgoing=5, **extra):
    result = dict(done=True, message={"role": "assistant", "content": text},
                  prompt_eval_count=incoming, eval_count=outgoing, **extra)
    return json.dumps(result).encode()


@pytest.fixture
def local():
    server = FakeOllama()
    try:
        yield server
    finally:
        server.close()


def ask(port, name="test:1b"):
    return model.chat(port, name, "Local", "Question", 5, 160, 0.2, -1)


def test_chat_is_still_text_and_counts_come_from_the_verified_response(local):
    local.raw = response("  33  ", prompt_eval_cached_count=12)
    with model.meter(("test:1b",)) as usage:
        assert ask(local.port) == "33"
    assert (usage.model, usage.input_tokens, usage.output_tokens, usage.calls) == ("test:1b", 41, 5, 1)
    assert usage.internal_input == usage.internal_output == 0
    local.raw = response("Other answer", 32, 6)
    assert ask(local.port) == "Other answer"
    assert (usage.input_tokens, usage.output_tokens, usage.calls) == (41, 5, 1)
    assert len(local.calls) == len(local.shows) == 2


@pytest.mark.parametrize("invalid", [None, False, True, -1, 1.0, "5", [], {}, 2**31, 10**100])
def test_counters_are_independent_and_malformed_is_unknown_not_zero(local, invalid):
    with model.meter() as usage:
        local.raw = response("First", invalid, 0)
        assert ask(local.port) == "First"
        assert (usage.input_tokens, usage.output_tokens) == (None, 0)
        local.raw = response("Last", 0, invalid)
        assert ask(local.port) == "Last"
        assert (usage.input_tokens, usage.output_tokens, usage.calls) == (0, None, 2)


def test_unreported_counters_stay_unknown(local):
    with model.meter() as usage:
        assert ask(local.port) == local.answer
    assert usage.model == "test:1b" and usage.calls == 1
    assert usage.input_tokens is usage.output_tokens is None


@pytest.mark.parametrize("name,reported", [
    ("test", "test:latest"), ("test:latest", "test"), ("private:5000/org/test", "private:5000/org/test:latest"),
    ("org/test:1b", "org/test:1b"),
])
def test_chat_accepts_the_default_tag_and_keeps_the_configured_name(local, name, reported):
    local.models = [name]
    local.raw = response(model=reported)
    with model.meter((name,)) as usage:
        assert ask(local.port, name) == "Answer"
    assert usage.model == name and usage.calls == 1


@pytest.mark.parametrize("reported", ["other:1b", "test", "test:latest", "org/test:1b", "test:1B", "", None, 1])
def test_chat_rejects_a_contradictory_model_before_recording_counts(local, reported):
    local.raw = response(model=reported)
    with model.meter() as usage, pytest.raises(model.ModelError) as exc:
        ask(local.port)
    assert exc.value.code == "invalid" and not exc.value.retryable
    assert usage.model is None and usage.calls == 0


def test_remaining_output_limits_main_generation_only(local):
    local.raw = response()
    with model.meter(output_limit=6):
        with model.generation_stage("query"):
            ask(local.port)
        ask(local.port)
        with pytest.raises(model.ModelError, match="byte limit"):
            model.reject_metered_cut()
    ask(local.port)
    assert [q["options"]["num_predict"] for q in local.calls] == [160, 6, 160]


@pytest.mark.parametrize("raw", [response(remote_host="unexpected"), response(done_reason="length"),
                                response(""), b'{"done":false,"eval_count":15}'])
def test_rejected_and_cut_answers_cannot_charge(local, raw):
    local.raw = raw
    with model.meter() as usage, pytest.raises(model.ModelError):
        ask(local.port)
    assert usage.model is usage.input_tokens is usage.output_tokens is None
    assert usage.calls == 0


def test_exact_allow_list_checked_before_show_and_restored_after_failure(local):
    with model.meter(("test:1b",)) as outer:
        with pytest.raises(model.ModelError) as error, model.meter(("test:1B", "test", "test:1b-2")):
            ask(local.port)
        assert error.value.code == "model_denied" and not error.value.retryable
        assert not local.shows and not local.calls
        ask(local.port)
    assert outer.calls == 1


def test_parallel_generations_and_reused_threads_are_isolated(monkeypatch):
    barrier = threading.Barrier(4)

    def call(port, method, path, payload, timeout):
        if path == "/api/show":
            return 200, b'{"details":{"format":"gguf"}}'
        barrier.wait(timeout=5)
        return 200, response(str(port), port, port + 7)

    monkeypatch.setattr(model, "_call", call)

    def question(i):
        name = "model-%s" % i
        with model.meter((name,)) as usage:
            assert ask(i, name) == str(i)
        return usage.model, usage.input_tokens, usage.output_tokens, usage.calls

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(question, range(16))) == [("model-%s" % i, i, i + 7, 1) for i in range(16)]


def router():
    return routing.Router(parse(dict(
        home="worker", model="small",
        router=dict(enabled=True, model="selector", fallback="brief"),
        profiles=dict(brief=dict(description="Short answers"),
                      deep=dict(description="Several steps", model="large"),
                      guide=dict(description="Atlas handbook", model="book", knowledge="maps", translate_via="en")),
        knowledge=dict(maps=dict(database="maps.db", sources=["maps.md"], keywords=["Atlas"], languages=["en"])))))


def test_translation_and_selection_count_separately_from_the_grounded_answer(monkeypatch):
    calls = []
    replies = iter([response("es", 11, 1), response("What is Atlas?", 12, 2),
                    response("A map.", 300, 7), response("Un mapa.", 13, 3)])

    def call(port, method, path, payload, timeout):
        if path == "/api/show":
            return 200, b'{"details":{"format":"gguf"}}'
        calls.append(payload["model"])
        if path == "/v1/systemone":
            return 200, json.dumps(dict(model="selector", answers=dict(route=dict(type="choice", choice="guide")),
                                        prompt_eval_count=6, eval_count=1)).encode()
        return 200, next(replies)

    monkeypatch.setattr(model, "_call", call)
    monkeypatch.setattr(knowledge, "lookup", lambda *args: ["Atlas is a map."])
    with model.meter(("book",)) as usage:
        assert router().answer("¿Qué es Atlas?", model.chat) == "Un mapa."
    assert calls == ["selector"] + ["book"] * 4
    assert (usage.calls, usage.model, usage.input_tokens, usage.output_tokens) == (5, "book", 300, 7)
    assert (usage.internal_input, usage.internal_output) == (42, 7)


@pytest.mark.parametrize("fallback", [False, True])
def test_restricted_profile_or_fallback_never_receives_the_question(monkeypatch, fallback):
    subject = router()
    shown = []
    monkeypatch.setattr(routing, "decide", lambda *args: "deep")

    def show(port, name, **kwargs):
        shown.append(name)
        raise model.ModelError("unreachable", "Large offline", False)

    monkeypatch.setattr(model, "where", show)
    with model.meter(("large" if fallback else "small",)) as usage, pytest.raises(model.ModelError) as error:
        subject.answer("Question", lambda *args: pytest.fail("A disallowed model received the question"))
    assert shown == (["large"] if fallback else [])
    assert error.value.code == "model_denied" and not error.value.retryable
    assert usage.calls == 0 and usage.model is None
    assert not any(subject.active.values())

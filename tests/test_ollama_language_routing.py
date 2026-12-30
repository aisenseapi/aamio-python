"""Standalone document routing with a scripted local model. No GPU, network or external index."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio_ollama import knowledge, model, protocol, routing
from aamio_ollama.config import parse


def settings():
    return dict(
        home="worker", model="brief", model_parallel=8, model_timeout=15, max_question_bytes=128,
        instances=dict(left=dict(port=11434, max_parallel=1), right=dict(port=11435, max_parallel=1),
                       index=dict(port=11437, max_parallel=1)),
        router=dict(enabled=True, model="selector", ollama_port=11436, fallback="general"),
        profiles=dict(general=dict(description="Everyday questions"),
                      maths=dict(description="Calculations", model="compute"),
                      guide=dict(description="Atlas reference", model="guide-model", system="Local guide.",
                                 instances=["left", "right"], max_parallel=2, max_per_instance=1,
                                 knowledge="maps", verify_intent=True, translate_via="en",
                                 max_answer_bytes=64, temperature=0.5)),
        knowledge=dict(maps=dict(instance="index", database="maps.db", sources=["maps.md"],
                                 keywords=["Atlas"], languages=["en", "nb"], missing="No verified map.")))


@pytest.fixture
def local(monkeypatch):
    state = SimpleNamespace(route="guide", routes=[], lookups=[], calls=[], hits=["Atlas handbook"])

    def decide(settings, profiles, question, *args):
        state.routes.append(question)
        return state.route

    def lookup(kb, question, deadline, guard):
        state.lookups.append((kb.name, question))
        return state.hits

    def chat(port, name, system, text, timeout, tokens, temp, keep_alive, **options):
        state.calls.append(SimpleNamespace(port=port, name=name, system=system, text=text,
                                           timeout=timeout, temp=temp, options=options))
        if not state.responses:
            pytest.fail("Unexpected extra model call")
        reply = state.responses.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def ask(question, *replies):
        state.responses = list(replies)
        result = state.router.answer(question, chat)
        assert not state.responses
        return result

    monkeypatch.setattr(routing, "decide", decide)
    monkeypatch.setattr(model, "where", lambda *a, **kw: None)
    state.native_lookup = knowledge.lookup
    monkeypatch.setattr(knowledge, "lookup", lookup)
    state.router = routing.Router(parse(settings()))
    state.ask = ask
    state.chat = chat
    yield state
    for slots in (state.router.ports, state.router.active, state.router.by_profile):
        assert not any(slots.values())


@pytest.mark.parametrize("route", ["general", "maths"])
def test_document_limit_misclassified_as_math_is_recovered_once(local, route):
    local.route = route
    question = "How many regions does Atlas support?"
    assert local.ask(question, "YES", "en", "Eight.") == "Eight."
    assert local.routes == [question]
    assert local.lookups == [("maps", question)]
    assert {c.name for c in local.calls} == {"guide-model"}
    assert "Atlas" in local.calls[0].system
    assert local.router.counters["language.intent.sent.guide"] == 1
    assert local.router.counters["answered.guide"] == 1


@pytest.mark.parametrize("route,question,expected", [
    ("maths", "Two Atlas books at 3 each?", "compute"),
    ("general", "Quote the title Atlas.", "brief"),
    ("guide", "Oversett til engelsk: Hva er Atlas?", "brief"),
    ("guide", "Please rewrite the Atlas sentence.", "brief"),
])
def test_other_intents_skip_search_and_keep_the_appropriate_model(local, route, question, expected):
    local.route = route
    assert local.ask(question, "NO", "done") == "done"
    assert [c.name for c in local.calls] == ["guide-model", expected]
    assert local.calls[-1].text == question
    assert local.routes == [question] and not local.lookups


@pytest.mark.parametrize("route,expected", [("general", "brief"), ("maths", "compute"), ("guide", "brief")])
def test_partial_word_does_not_leak_into_document_route(local, route, expected):
    local.route = route
    assert local.ask("AtlasPlus?", "done") == "done"
    assert [c.name for c in local.calls] == [expected] and not local.lookups


@pytest.mark.parametrize("verify,via,route,replies,lookups", [
    (False, "off", "guide", ["ok"], 1),
    (False, "en", "maths", ["ok"], 0),
    (False, "en", "guide", ["nb", "ok"], 1),
    (True, "off", "general", ["YES", "ok"], 1),
])
def test_translation_and_intent_are_independent(local, verify, via, route, replies, lookups):
    raw = settings()
    raw["profiles"]["guide"].update(verify_intent=verify, translate_via=via)
    local.router = routing.Router(parse(raw))
    local.route = route
    assert local.ask("Atlas?", *replies) == "ok"
    assert len(local.lookups) == lookups


@pytest.mark.parametrize("code", ["en", "nb", "no", "und"])
def test_supported_or_undetermined_language_goes_directly_to_search(local, code):
    question = "Atlas? `atlas read` --now https://maps.example/en"
    assert local.ask(question, code, "answer") == "answer"
    assert "atlas read" not in local.calls[0].text
    assert "https:" not in local.calls[0].text and "--now" not in local.calls[0].text
    assert local.lookups == [("maps", question)]
    assert local.router.counters["language.unknown" if code == "und" else "language.direct"] == 1


def test_only_code_does_not_need_a_language_model_call(local):
    question = "`Atlas help`"
    assert local.ask(question, "example") == "example"
    assert local.lookups == [("maps", question)]


def test_measurements_are_excluded_from_detection_and_restored_at_lookup(local):
    question = "¿Atlas ofrece 99,9999% con 2 equipos?"
    result = local.ask(question, "es", "Does Atlas offer [[KEEP0]] with 2 units?",
                       "No guarantee for 99,9999%.", "Sin garantía de [[KEEP0]].")
    assert result == "Sin garantía de 99,9999%."
    assert "99" not in local.calls[0].text and "2" not in local.calls[0].text
    assert local.lookups == [("maps", "Does Atlas offer 99,9999% with 2 units?")]


def test_secondary_intent_uses_operator_keywords_as_well_as_description(local):
    raw = settings()
    raw["knowledge"]["maps"]["keywords"] = ["TrailDemo", "TrailDemos"]
    local.router = routing.Router(parse(raw))
    local.route = "maths"
    assert local.ask("Hvor lenge varer TrailDemos prøve?", "YES", "nb", "En uke.") == "En uke."
    assert all(s in local.calls[0].system for s in ("Atlas reference", "TrailDemo", "TrailDemos"))
    assert len(local.lookups) == 1


def test_translate_once_each_way_with_only_one_grounded_lookup(local):
    question = "¿Cómo usar Atlas `atlas run` --now?"
    answer = local.ask(question, "es", "How to use Atlas [[KEEP0]] [[KEEP1]]?",
                       "See https://maps.example/run in 20 seconds.", "Ver [[KEEP0]] en 20 segundos.")
    assert answer == "Ver https://maps.example/run en 20 segundos."
    query = "How to use Atlas `atlas run` --now?"
    assert local.routes == [question] and local.lookups == [("maps", query)]
    detect, forward, grounded, backward = local.calls
    assert all(c.port in (11434, 11435) and c.name == "guide-model" for c in local.calls)
    assert all(c.temp == 0 and "Local guide." not in c.system for c in (detect, forward, backward))
    assert "English" in forward.system and "Spanish" in backward.system
    assert forward.text == "¿Cómo usar Atlas [[KEEP0]] [[KEEP1]]?"
    assert backward.text == "See [[KEEP0]] in 20 seconds."
    assert "Local guide." in grounded.system and grounded.temp == 0.5
    assert json.loads(grounded.text) == {"question": query, "excerpts": local.hits}
    assert local.router.counters["language.completed"] == 1
    assert local.router.counters["language.translated"] == 1


def test_non_english_pivot_is_selected_by_configuration(local):
    raw = settings()
    raw["profiles"]["guide"]["translate_via"] = "nb"
    local.router = routing.Router(parse(raw))
    assert local.ask("¿Atlas?", "es", "Hva er Atlas?", "Et kart.", "Un mapa.") == "Un mapa."
    assert "Norwegian" in local.calls[1].system
    assert local.lookups == [("maps", "Hva er Atlas?")]


def test_no_hit_preserves_operator_message_with_no_general_answer(local):
    local.hits = []
    assert local.ask("¿Atlas?", "es", "Atlas?") == "No verified map."
    assert local.lookups == [("maps", "Atlas?")]
    assert local.router.counters["knowledge.miss"] == 1


@pytest.mark.parametrize("worker_limit,profile_limit", [(32, 64), (64, 32)])
def test_only_the_final_reply_is_fitted_to_the_smaller_json_limit(local, worker_limit, profile_limit):
    raw = settings()
    raw["max_answer_bytes"] = worker_limit
    raw["profiles"]["guide"]["max_answer_bytes"] = profile_limit
    local.router = routing.Router(parse(raw))
    intermediate, final = "A complete answer. " * 8, 'æ"\n🌊' * 30
    actual = local.ask("¿Atlas?", "es", "Atlas?", intermediate, final)
    assert local.calls[-1].text == intermediate
    assert actual == protocol.fit(final, 32)[0]
    assert protocol.json_size(actual) <= 32


@pytest.mark.parametrize("route,replies", [
    ("general", ["YES and NO"]),
    ("guide", ["en-US"]),
    ("guide", ["es", "missing keyword"]),
    ("guide", ["es", "Atlas " + "ñ" * 62]),
    ("guide", ["es", ""]),
])
def test_invalid_intermediate_results_never_trigger_a_lookup_or_fallback(local, route, replies):
    local.route = route
    with pytest.raises(model.ModelError) as error:
        local.ask("Atlas?", *replies)
    assert error.value.code == "invalid"
    assert not local.lookups
    assert local.router.counters["language.failed"] == 1
    assert all(c.name == "guide-model" for c in local.calls)


@pytest.mark.parametrize("translation", [
    "Atlas 42", "Atlas [[KEEP0]] [[KEEP0]] 42", "Atlas [[KEEP1]] 42",
    "Atlas [[KEEP0]] 42 https://new.example/path", "Atlas [[KEEP0]] 42 --new",
    "Atlas [[KEEP0]] 43", "Atlas [[KEEP0]] 42 42", "Atlas [[KEEP0]] -42",
])
def test_changed_literal_or_number_in_translation_is_rejected(local, translation):
    with pytest.raises(model.ModelError) as error:
        local.ask("Atlas `run` 42", "es", translation)
    assert error.value.code == "invalid" and not local.lookups


def test_unsafe_reverse_translation_never_returns_the_intermediate_answer(local):
    with pytest.raises(model.ModelError) as error:
        local.ask("Atlas?", "es", "Atlas?", "Use `atlas` at 12:00.", "Use [[KEEP0]] a las 13:00.")
    assert error.value.code == "invalid" and error.value.partial is None
    assert local.lookups == [("maps", "Atlas?")]


@pytest.mark.parametrize("step", range(5), ids=["intent", "detect", "query", "grounded", "reply"])
def test_ambiguous_model_failure_at_any_step_is_final_and_private(local, step):
    local.route = "maths"
    failure = model.ModelError("incomplete", "private", True, partial="intermediate text")
    replies = ["YES", "es", "Atlas?", "Internal answer"][:step]
    with pytest.raises(model.ModelError) as error:
        local.ask("Atlas?", *replies, failure)
    assert error.value.code == "incomplete" and not error.value.retryable
    assert error.value.partial is None and error.value.max_answer_bytes == 64
    assert len(local.calls) == step + 1 and len(local.lookups) == (step >= 3)
    assert local.routes == ["Atlas?"]
    assert all(c.name == "guide-model" for c in local.calls)


def test_each_model_call_consumes_the_same_deadline(local, monkeypatch):
    clock = SimpleNamespace(now=0)
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr(routing, "time", clock)
    local.route = "maths"
    local.responses = ["YES", "es", "Atlas?", "Answer", "Respuesta"]

    def slow(*args, **kwargs):
        clock.now += 4
        return local.chat(*args, **kwargs)

    with pytest.raises(model.ModelError) as error:
        local.router.answer("Atlas?", slow)
    assert error.value.code == "timeout" and error.value.partial is None
    assert [c.timeout for c in local.calls] == [15, 11, 7, 3]


def test_auxiliary_call_cannot_move_outside_the_profile_on_failed_preflight(local):
    checked = []
    local.router.guard = lambda port: checked.append(port) or False
    with pytest.raises(model.ModelError) as error:
        local.ask("Atlas?")
    assert error.value.code == "unreachable"
    assert set(checked) == {11434, 11435}
    assert not local.calls and not local.lookups


def test_selector_failure_never_uses_an_intent_guess(local, monkeypatch):
    def unavailable(*args):
        raise model.ModelError("unreachable", "selector offline", False)

    monkeypatch.setattr(routing, "decide", unavailable)
    with pytest.raises(model.ModelError) as error:
        local.ask("Atlas?")
    assert error.value.code == "unreachable"
    assert not local.calls and not local.lookups


def test_ambiguous_rescue_never_chooses_the_first_matching_collection(local):
    raw = settings()
    raw["profiles"]["trail"] = dict(description="Hiking guide", knowledge="hikes", verify_intent=True)
    raw["knowledge"]["hikes"] = dict(database="hikes.db", sources=["hikes.md"], keywords=["Hikes"])
    local.router = routing.Router(parse(raw))
    local.route = "general"
    with pytest.raises(model.ModelError) as error:
        local.ask("Compare Atlas and Hikes")
    assert error.value.code == "invalid" and not local.calls and not local.lookups
    local.route = "trail"
    assert local.ask("Compare Atlas and Hikes", "Trail details") == "Trail details"
    assert local.lookups == [("hikes", "Compare Atlas and Hikes")]


def test_rejected_document_choice_goes_straight_to_general_fallback(local):
    raw = settings()
    raw["profiles"]["trail"] = dict(description="Hiking guide", knowledge="hikes", verify_intent=True)
    raw["knowledge"]["hikes"] = dict(database="hikes.db", sources=["hikes.md"], keywords=["Hikes"])
    local.router = routing.Router(parse(raw))
    # The selector picked Atlas. Only Hikes matches, but rescue is for general choices.
    assert local.ask("How many routes does Hikes cover?", "General reply") == "General reply"
    assert [c.name for c in local.calls] == ["brief"]
    assert local.router.counters["knowledge.skipped"] == 1 and not local.lookups


@pytest.mark.parametrize("question,replies", [
    ("How many routes does Hikes cover?", ()),
    ("Translate Atlas and Hikes to French.", ("NO",)),
])
def test_rejected_document_choice_cannot_enter_another_document_fallback(local, question, replies):
    raw = settings()
    raw["profiles"]["general"]["knowledge"] = "hikes"
    raw["knowledge"]["hikes"] = dict(database="hikes.db", sources=["hikes.md"], keywords=["Hikes"])
    local.router = routing.Router(parse(raw))
    with model.meter() as usage:
        assert local.ask(question, *replies) == "No verified map."
    assert usage.local_notice and not local.lookups
    assert all(c.name == "guide-model" for c in local.calls)


def test_translation_without_keyword_gate_still_uses_only_the_chosen_profile(local):
    raw = settings()
    raw["profiles"]["guide"]["verify_intent"] = False
    raw["knowledge"]["maps"]["keywords"] = []
    local.router = routing.Router(parse(raw))
    local.route = "general"
    assert local.ask("¿Dónde?", "Here.") == "Here."
    assert not local.lookups
    local.route = "guide"
    assert local.ask("¿Dónde?", "es", "Where?", "Here.", "Aquí.") == "Aquí."
    assert local.lookups == [("maps", "Where?")]


def test_blocked_embedding_wait_is_bounded_and_never_generates_an_answer(local, monkeypatch):
    waits = []

    def unavailable(predicate, timeout):
        assert not predicate()
        waits.append(timeout)
        return False

    monkeypatch.setattr(local.router.lock, "wait_for", unavailable)
    with local.router.embedding_slot(local.router.collections["maps"]):
        with pytest.raises(model.ModelError) as error:
            local.ask("¿Atlas?", "es", "Atlas?")
    assert error.value.code == "unreachable" and not local.lookups
    assert len(waits) == 1 and 0 < waits[0] <= 3
    assert local.router.counters["embedding.busy"] == 1


def test_only_failed_preflight_can_try_the_other_instance(local):
    local.router.guard = lambda port: port != 11434
    assert local.ask("¿Atlas?", "es", "Atlas?", "Answer", "Respuesta") == "Respuesta"
    assert [c.port for c in local.calls] == [11435] * 4
    assert local.lookups == [("maps", "Atlas?")]
    assert local.router.counters["language.detect.unavailable.guide"] == 1


def test_document_fallback_without_keywords_in_input_never_starts_translation_or_opens_index(local, monkeypatch):
    raw = settings()
    raw["router"]["fallback"] = "guide"
    raw["profiles"]["guide"]["verify_intent"] = False
    local.router = routing.Router(parse(raw))
    monkeypatch.setattr(knowledge, "lookup", local.native_lookup)
    monkeypatch.setattr(knowledge, "_open", lambda kb: pytest.fail("Opened an unrelated index"))
    with local.router.embedding_slot(local.router.collections["maps"]):
        assert local.ask("Translate a poem.") == "No verified map."
    assert not local.calls and not any(k.startswith("language.") for k in local.router.counters)


def test_burst_keeps_language_and_evidence_local_to_each_question(local):
    start = threading.Barrier(8, timeout=5)
    both_slots = threading.Barrier(2, timeout=5)

    def ask(i):
        code = ("es", "fr", "en", "nb")[i % 4]
        label = chr(ord("a") + i)
        question = f"Atlas {code} {label} {i}"
        translated = code in ("es", "fr")
        query = f"Atlas en {i}" if translated else question

        def chat(port, name, system, text, *args, **kwargs):
            assert name == "guide-model" and port in (11434, 11435)
            if "Identify the language" in system:
                both_slots.wait()
                assert text == f"Atlas {code} {label}"
                return code
            if "Translate every sentence" in system:
                if text == question:
                    return query
                assert text == f"Result {i}"
                assert ("Spanish" if code == "es" else "French") in system
                return f"{code} {i}"
            assert json.loads(text)["question"] == query
            return f"Result {i}" if translated else f"{code} {i}"

        start.wait()
        assert local.router.answer(question, chat) == f"{code} {i}"

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(ask, range(8)))
    assert len(local.routes) == len(local.lookups) == 8
    assert local.router.counters["language.direct"] == 4
    assert local.router.counters["language.completed"] == 4

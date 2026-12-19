"""The numbers of a translation, and the language steps through the real index and the worker.

Offline. The translator is a function of the text it was given, as a careful model is: it copies the placeholders.
Ollama is a fake on the one call the package makes to it.
"""
from collections import Counter
from dataclasses import replace
import json
from pathlib import Path
import sys
import time

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio_ollama import config, knowledge, language, model, protocol
from aamio_ollama.config import ConfigError, parse
from aamio_ollama.worker import Worker


def translated(text, source, target, render):
    return language.translate(lambda stage, rules, masked, tokens: render(masked), "reply", text, source, target, 200)


SAME = [
    ("percent with a space", "en", "nb", "About 50% of the quota is left.", "Omtrent 50 % av kvoten er igjen."),
    ("percent with a no-break space", "en", "fr", "About 50% of the quota is left.", "Il reste environ 50\u00a0% du quota."),
    ("range with a dash", "en", "nb", "Wait 5-10 minutes.", "Vent 5\u201310 minutter."),
    ("range in words", "en", "es", "Wait 5-10 minutes.", "Espera de 5 a 10 minutos."),
    ("range of profiles", "en", "nb", "The router takes 2-26 profiles.", "Ruteren tar 2 til 26 profiler."),
    ("minus sign", "en", "sv", "It can be -5 degrees.", "Det kan vara \u22125 grader."),
    ("dash as minus", "en", "nb", "It can be -5 degrees.", "Det kan bli \u20135 grader."),
    ("full-width digits", "en", "ja", "Up to 8 places.", "\u6700\u5927\uff18\u304b\u6240\u3002"),
    ("arabic-indic digits", "en", "ar", "It lives 3600 seconds.", "\u064a\u0639\u064a\u0634 \u0663\u0666\u0660\u0660 \u062b\u0627\u0646\u064a\u0629."),
    ("one hour in digits", "en", "ja", "3600 seconds (one hour)", "3600\u79d2\uff081\u6642\u9593\uff09"),
    ("one hour in full-width digits", "en", "ja", "3600 seconds (one hour)", "3600\u79d2\uff08\uff11\u6642\u9593\uff09"),
    ("plain number", "en", "es", "The inbox lives 3600 seconds.", "La bandeja vive 3600 segundos."),
]


@pytest.mark.parametrize("label,source,target,text,reply", SAME, ids=[case[0] for case in SAME])
def test_a_number_written_the_way_of_the_other_language_is_the_same_number(label, source, target, text, reply):
    assert translated(text, source, target, lambda masked: reply) == reply


def test_a_decimal_a_version_and_a_time_come_back_as_they_were_written():
    def german(masked):
        return masked.replace("Version", "Die Version").replace("takes", "braucht").replace("seconds at", "Sekunden um")
    assert translated("Version 0.7.22 takes 1.5 seconds at 12:30.", "en", "de", german) == \
        "Die Version 0.7.22 braucht 1.5 Sekunden um 12:30."


CHANGED = [
    ("another number", "The inbox lives 3600 seconds.", "La bandeja vive 600 segundos."),
    ("a number lost", "Up to 8 places in 2 calls.", "Hasta 8 lugares."),
    ("a number added", "Up to 8 places.", "Hasta 8 lugares en 2 llamadas."),
    ("a number twice", "Up to 8 places.", "Hasta 8 u 8 lugares."),
    ("a sign added", "The offset is 42.", "El desfase es -42."),
    ("a sign lost", "The offset is -42.", "El desfase es 42."),
    ("a decimal written anew", "It takes 1.5 seconds.", "Tarda 1,5 segundos."),
    ("thousands grouped anew", "It lives 3600 seconds.", "Vive 3.600 segundos."),
    ("digits joined", "Ports 8 and 9.", "Puertos 89."),
    ("a leading zero lost", "Code 007 opens it.", "El c\u00f3digo 7 lo abre."),
    ("other digits in another script", "It lives 3600 seconds.", "\u064a\u0639\u064a\u0634 \u0663\u0666\u0660\u0661 \u062b\u0627\u0646\u064a\u0629."),
]


@pytest.mark.parametrize("label,text,reply", CHANGED, ids=[case[0] for case in CHANGED])
def test_a_number_that_changed_stops_the_translation(label, text, reply):
    with pytest.raises(model.ModelError) as error:
        translated(text, "en", "es", lambda masked: reply)
    assert error.value.code == "invalid" and not error.value.retryable


@pytest.mark.parametrize("text,numbers", [
    ("5-10", {"5": 1, "10": 1}),
    ("5 - 10", {"5": 1, "10": 1}),
    ("-5", {"-5": 1}),
    ("(-5) and 5", {"-5": 1, "5": 1}),
    ("aamio-3", {"3": 1}),
    ("\u22125", {"-5": 1}),
    ("+5", {"5": 1}),
    ("50% and 50 %", {"50": 2}),
    ("\u0663\u0666\u0660\u0660", {"3600": 1}),
    ("007", {"007": 1}),
    ("no number", {}),
])
def test_a_plain_number_is_its_digits_and_a_minus_only_where_it_is_a_sign(text, numbers):
    assert language.plain_numbers(text) == Counter(numbers)


@pytest.mark.parametrize("reply", ["Ejecuta [[KEEP0]] ahora [[KEEPx]].", "Ejecuta [[KEEP0]] ahora [[KEEP",
                                   "  ", "Ejecuta ahora.", "Ejecuta [[KEEP0]] y [[KEEP0]] ahora."])
def test_a_translation_with_a_mark_that_is_not_one_of_its_own_or_with_nothing_in_it_is_refused(reply):
    with pytest.raises(model.ModelError) as error:
        translated("Run `x` now.", "en", "es", lambda masked: reply)
    assert error.value.code == "invalid"


def test_a_translation_with_nothing_in_it_is_refused_also_where_there_was_no_literal_to_miss():
    with pytest.raises(model.ModelError) as error:
        translated("Hello there.", "en", "es", lambda masked: " \n ")
    assert error.value.code == "invalid"


def test_a_text_that_holds_the_mark_itself_keeps_it_and_its_own_literal():
    def spanish(masked):
        assert masked == "Write [[KEEP0]] and [[KEEPX0]]."
        return masked.replace("Write", "Escribe").replace("and", "y")
    assert translated("Write [[KEEP0]] and `x`.", "en", "es", spanish) == "Escribe [[KEEP0]] y `x`."


class Ollama:
    """The selector, the embedding and the chat of one local Ollama, by the path each asks."""

    def __init__(self):
        self.choice = "manual"
        self.chats, self.embedded, self.replies = [], [], []
        self.thinking = [True, False]

    def __call__(self, port, method, path, payload, timeout):
        assert 0 < timeout <= 120
        if path == "/api/show":
            response = {"details": {"format": "gguf"}, "thinking": {"values": self.thinking}}
        elif path == "/api/tags":
            response = {"models": [{"name": "embeddinggemma:latest", "digest": "a" * 64}]}
        elif path == "/api/embed":
            self.embedded.extend(payload["input"])
            response = {"model": "embeddinggemma", "embeddings": [
                [1, 0, 0] if "acoustic" in q or "hear" in q else [0, 1, 0] if "board" in q else [0, 0, 1]
                for q in payload["input"]]}
        elif path == "/v1/systemone":
            response = {"model": "selector", "answers": {"route": {"type": "choice", "choice": self.choice}}}
        elif path == "/api/chat":
            self.chats.append(payload)
            reply = self.replies.pop(0)
            response = reply if isinstance(reply, dict) else {"done": True, "message": {"role": "assistant", "content": reply}}
        else:
            pytest.fail("Unexpected endpoint " + path)
        return 200, json.dumps(response).encode()


CUT = {"done": True, "done_reason": "length", "message": {"role": "assistant", "content": "Yes, by"}}


@pytest.fixture
def local(tmp_path, monkeypatch):
    source = tmp_path / "guide.md"
    source.write_text("# Earshot\nacoustic example\n\n# Board\nboard offer", encoding="utf8")
    fake = Ollama()
    monkeypatch.setattr(model, "_call", fake)
    kb = config.Knowledge("docs", str(tmp_path / "index.db"), (str(source),), missing="No source.", keywords=("Demo",),
                          languages=("en", "nb"))
    knowledge.sync(kb)
    fake.embedded.clear()
    return fake, kb


def worker(kb, think=None, via="en", limit=200, **settings):
    cfg = parse({"home": "h", "model": "local", "system": "Be brief.", **settings})
    general = config.Profile("general", "short", "local", None, 96, (11434,), 4)
    docs = replace(general, name="manual", knowledge=kb.name, description="product", system="Product help",
                   max_answer_bytes=limit, translate_via=via, think=think)
    return Worker(replace(cfg, instances=(config.Instance("local", 11434, max_parallel=4),), knowledge=(kb,),
                          profiles=(general, docs), router=config.Router(enabled=True, model="selector", fallback="general")))


SPANISH = "Demo \u00bfpuedo o\u00edrlo?"


def test_a_question_in_another_language_is_looked_up_once_in_the_real_index_and_answered_in_its_own(local):
    fake, kb = local
    fake.replies = ["es", "Demo can I hear it?", "Yes, by sound.", "S\u00ed, por sonido."]
    w = worker(kb)
    assert w._ask_model(SPANISH) == "S\u00ed, por sonido."
    assert len(fake.embedded) == 1 and fake.embedded[0].endswith("Demo can I hear it?")
    grounded = json.loads(fake.chats[2]["messages"][1]["content"])
    assert grounded["question"] == "Demo can I hear it?" and [hit["title"] for hit in grounded["excerpts"]] == ["Earshot"]
    # The language is named in a few tokens. A translation and the answer have the profile's own room.
    assert [chat["options"]["num_predict"] for chat in fake.chats] == [12, 96, 96, 96]
    assert [chat["options"]["temperature"] for chat in fake.chats] == [0.0, 0.0, 0.2, 0.0]
    assert not any(w.router.ports.values()) and not any(w.router.active.values())


@pytest.mark.parametrize("think,asked", [(None, [None, None, None, None]), (True, [False, False, True, False]),
                                         (False, [False, False, False, False])])
def test_the_short_steps_do_not_think_and_the_answer_thinks_as_its_profile_says(local, think, asked):
    fake, kb = local
    fake.replies = ["es", "Demo can I hear it?", "Yes, by sound.", "S\u00ed, por sonido."]
    assert worker(kb, think)._ask_model(SPANISH) == "S\u00ed, por sonido."
    assert [chat.get("think") for chat in fake.chats] == asked


def test_a_model_that_only_thinks_fails_the_short_step_and_no_model_is_asked(local):
    fake, kb = local
    fake.thinking = [True]
    with pytest.raises(model.ModelError) as error:
        worker(kb, True)._ask_model(SPANISH)
    assert error.value.code == "unsupported_think" and not fake.chats and not fake.embedded


def test_an_unfinished_answer_in_a_covered_language_still_comes_marked_as_cut(local):
    fake, kb = local
    fake.replies = ["en", CUT]
    with pytest.raises(model.ModelError) as error:
        worker(kb)._ask_model("Demo can I hear it?")
    assert error.value.code == "incomplete" and error.value.partial == "Yes, by"


def test_an_unfinished_answer_on_the_way_to_a_translation_gives_no_part_of_it(local):
    fake, kb = local
    fake.replies = ["es", "Demo can I hear it?", CUT]
    with pytest.raises(model.ModelError) as error:
        worker(kb)._ask_model(SPANISH)
    assert error.value.code == "incomplete" and error.value.partial is None and not error.value.retryable


def test_nothing_found_after_a_translation_gives_the_operator_s_text_as_written(local):
    fake, kb = local
    fake.replies = ["es", "Demo something else entirely?"]
    assert worker(kb)._ask_model("Demo \u00bfotra cosa?") == "No source."
    assert len(fake.chats) == 2 and len(fake.embedded) == 1


def test_a_translated_answer_is_fitted_to_the_worker_s_size_when_its_profile_sets_none(local):
    fake, kb = local
    fake.replies = ["es", "Demo can I hear it?", "Yes, by sound.", "S\u00ed, por sonido. " * 20]
    w = worker(kb, limit=None, max_answer_bytes=40)
    result = w._ask_model(SPANISH)
    assert result.endswith("\u2026") and protocol.json_size(result) <= 40
    assert w.router.snapshot()["counts"]["language.trimmed"] == 1


@pytest.mark.parametrize("via,replies", [("off", ["Yes, by sound. " * 20]), ("en", ["en", "Yes, by sound. " * 20])])
def test_an_answer_from_documents_in_a_covered_language_is_fitted_to_its_profile_s_size(local, via, replies):
    fake, kb = local
    fake.replies = list(replies)
    w = worker(kb, via=via, limit=40)
    result = w._ask_model("Demo can I hear it?")
    assert result.endswith("\u2026") and protocol.json_size(result) <= 40
    assert w.router.snapshot()["counts"]["trimmed.manual"] == 1


def test_an_instance_that_fails_its_check_gives_an_error_that_keeps_the_profile_s_size(local):
    fake, kb = local
    w = worker(replace(kb, ollama_port=11437), via="off", limit=64)
    w.router.guard = lambda port: port != 11434
    with pytest.raises(model.ModelError) as error:
        w._ask_model("Demo can I hear it?")
    assert error.value.code == "unreachable" and error.value.max_answer_bytes == 64
    assert len(fake.embedded) == 1 and not fake.chats


def no_wait(*args, **kwargs):
    pytest.fail("A profile without the language settings waited")


def test_a_documentation_profile_without_the_new_settings_is_refused_at_once_as_before(local, monkeypatch):
    fake, kb = local
    w = worker(kb, via="off")
    docs = w.router.profiles["manual"]
    monkeypatch.setattr(w.router.lock, "wait_for", no_wait)
    monkeypatch.setattr(w.router.lock, "wait", no_wait)
    w.router.ports[11434] = 4
    with pytest.raises(model.ModelError) as error:
        w._ask_model("Demo can I hear it?")
    assert error.value.code == "unreachable" and not fake.chats and not fake.embedded
    w.router.ports[11434] = 0
    w.router.active["manual"] = docs.max_parallel
    assert w.router.reserve(docs, set(), time.monotonic() + 3) is None


def test_a_profile_with_a_language_step_waits_a_moment_for_a_place_of_its_own(local, monkeypatch):
    fake, kb = local
    w = worker(kb)
    docs = w.router.profiles["manual"]
    waits = []

    def freed(timeout):
        waits.append(timeout)
        w.router.active["manual"] -= 1

    monkeypatch.setattr(w.router.lock, "wait", freed)
    w.router.active["manual"] = docs.max_parallel
    assert w.router.reserve(docs, set(), time.monotonic() + 3) == 11434
    assert len(waits) == 1 and 0 < waits[0] <= 3
    assert w.router.active["manual"] == docs.max_parallel and w.router.ports[11434] == 1


def settings():
    return dict(home="worker", model="local", router=dict(enabled=True, model="selector", fallback="general"),
                profiles=dict(general=dict(description="General questions"),
                              maps=dict(description="Map help", knowledge="atlas")),
                knowledge=dict(atlas=dict(database="atlas.db", sources=["maps.md"])))


def test_a_table_with_a_problem_of_its_own_is_not_also_said_to_be_undeclared():
    raw = settings()
    raw["knowledge"]["atlas"]["database"] = "atlas.txt"
    raw["profiles"]["maps"].update(translate_via="en", verify_intent=True)
    with pytest.raises(ConfigError) as error:
        parse(raw)
    assert error.value.problems == ["knowledge.atlas.database is a local .sqlite, .sqlite3 or .db path"]


def test_a_table_no_one_declared_is_still_said():
    raw = settings()
    raw["profiles"]["maps"]["knowledge"] = "other"
    with pytest.raises(ConfigError) as error:
        parse(raw)
    assert error.value.problems == ["profiles.maps.knowledge must name a declared knowledge table"]

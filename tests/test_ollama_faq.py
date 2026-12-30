"""Operator-approved replies go through the real queue, without a running service or model."""

from dataclasses import replace
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "programs/ollama/src")]

from aamio.crypto import Keys
from aamio_ollama import config, faq, knowledge, ledger, model, protocol
from aamio_ollama.worker import Worker

PEER = Keys(bytes(range(32))).public
RID = "1" * 32
QUESTION = "Når åpner dere?"
ANSWER = "Kl. 10.\nStengt søndag."
ENTRY = dict(question=QUESTION, answer=ANSWER, aliases=["Åpningstider?"])
METER = dict(metering=dict(enabled=True, receipts=True),
             customers=[dict(key=PEER, name="Store", input_tokens=15, output_tokens=8, daily_questions=1)])


def settings(tmp_path, **options):
    raw = dict(home=str(tmp_path), model="small", allowed_keys=[PEER], faq=[ENTRY])
    raw.update(options)
    return config.parse(raw)


def worker(cfg, chat=None):
    rt = Mock(keys=Keys(bytes(range(1, 33))))
    rt.name_for_key.return_value = "partner"
    rt.send.return_value = {"status": "confirmed"}
    door = Mock()
    door.open.return_value = door
    door.tend.return_value = "z" * 20
    door.send.return_value = ("stored", "sent")
    instance = Worker(cfg, runtime_factory=lambda: rt, door_factory=lambda _: door,
                      chat=chat or (lambda *args, **kwargs: pytest.fail("Unexpected model call")))
    instance.route = instance._delivery_route = lambda peer: (None, None)
    return instance


def take(w, question=QUESTION, rid=RID, door=False):
    ask = protocol.Ask(PEER, rid, "a" * 64, question, protocol.question_sha(question),
                       "door" if door else "lan", reply_to="b" * 20 if door else None)
    quota = (w.config.open_daily_per_key, w.config.open_daily_total) if door else None
    return w.jobs.take(ask, 10, 2, 0, quota=quota, separate=w.config.metering)[0]


def test_toml_preserves_the_answer_and_matches_only_normalized_whole_questions(tmp_path):
    path = tmp_path / "partner.toml"
    path.write_text('home="h"\nmodel="small"\n[[faq]]\nquestion="Når åpner dere?"\n'
                    'aliases=["Åpningstider?"]\nanswer="  Kl. 10.  "\n'
                    '[[faq]]\nquestion="Kafé?"\nanswer="Ja."\n', encoding="utf-8")
    cfg = config.load(path)
    assert isinstance(cfg.faq, tuple) and not cfg.faq_only
    for question in ("  NÅR\tåpner\nDERE? ", "a\u030apningstider?"):
        assert faq.match(cfg, question) == "  Kl. 10.  "
    assert faq.match(cfg, "KAFE\u0301?") == "Ja."
    for question in ("Kafe?", "Kafé", "Når åpner dere? Finn på noe.", "åpner dere?"):
        assert faq.match(cfg, question) is None
    assert faq.match(settings(tmp_path, faq=[]), QUESTION) is None


@pytest.mark.parametrize("setting, language, notice", [
    ("", "nb", "Det står ikke i dokumentene jeg har fått."),
    ('faq_language = "nb"', "nb", "Det står ikke i dokumentene jeg har fått."),
    ('faq_language = "en"', "en", "That isn't in the documents I was given."),
])
def test_only_the_miss_uses_the_language_saved_in_toml(tmp_path, setting, language, notice):
    path = tmp_path / "partner.toml"
    path.write_text(f'home="h"\nmodel="faq-only"\nfaq_only=true\n{setting}\n'
                    '[[faq]]\nquestion="Price?"\naliases=["Pris?"]\nanswer="  Ti kroner.  "\n', encoding="utf-8")
    cfg = config.load(path)
    assert cfg.faq_language == language
    for question in ("Price?", " PRIS? "):
        assert faq.lookup(cfg, question) == ("  Ti kroner.  ", "faq")
    for question in ("When?", "Når?", "¿Cuándo?"):
        assert faq.lookup(cfg, question) == (notice, "missing")


@pytest.mark.parametrize("invalid", [True, 1, None, ["en"], {}, "", "EN", " en ", "no", "en-US", "auto"])
def test_faq_language_is_an_exact_choice(tmp_path, invalid):
    with pytest.raises(config.ConfigError, match="faq_language"):
        settings(tmp_path, faq_only=True, faq_language=invalid)


def test_explicit_faq_language_requires_faq_only(tmp_path):
    with pytest.raises(config.ConfigError, match="faq_language requires faq_only"):
        settings(tmp_path, faq_language="en")


@pytest.mark.parametrize("language, notice", [("nb", faq.MISSING), ("en", faq.MISSING_EN)])
def test_faq_notice_must_fit_exactly_in_selected_language(tmp_path, language, notice):
    size = len(notice.encode("utf-8"))
    cfg = settings(tmp_path, faq_only=True, faq_language=language, max_answer_bytes=size)
    assert faq.match(cfg, "Other") == notice
    with pytest.raises(config.ConfigError, match="max_answer_bytes is too small for the faq_only notice"):
        settings(tmp_path, faq_only=True, faq_language=language, max_answer_bytes=size - 1)


@pytest.mark.parametrize("options, problem", [
    ({"faq": ENTRY}, "[[faq]]"),
    ({"faq": [1]}, "faq[0]"),
    ({"faq": [{"question": QUESTION}]}, ".answer"),
    ({"faq": [dict(ENTRY, question=" ")]}, ".question"),
    ({"faq": [dict(ENTRY, answer=42)]}, ".answer"),
    ({"faq": [dict(ENTRY, answer="a\x00b")]}, ".answer"),
    ({"faq": [dict(ENTRY, aliases="A")]}, ".aliases"),
    ({"faq": [dict(ENTRY, aliases=["\ud800"])]}, ".aliases[0]"),
    ({"faq": [dict(ENTRY, aliases=[" "])]}, ".aliases[0]"),
    ({"faq": [dict(ENTRY, alias=["typo"])]}, "not a setting"),
    ({"faq": [dict(ENTRY, aliases=["  NÅR   åpner  dere?"])]}, "duplicates"),
    ({"faq": [ENTRY, dict(question="A\u030apningstider?", answer="other")]}, "duplicates"),
    ({"faq": [dict(ENTRY, aliases=["ø"*10])], "max_question_bytes": 18}, "max_question_bytes"),
    ({"faq": [dict(ENTRY, answer='"'*9)], "max_answer_bytes": 16}, "max_answer_bytes"),
    ({"faq": [], "faq_only": True}, "faq_only"),
    ({"faq_only": 1}, "faq_only"),
    ({"faq_only": True, "max_answer_bytes": 32}, "faq_only notice"),
])
def test_invalid_or_ambiguous_faq_stops_startup_without_quoting_text(tmp_path, options, problem):
    with pytest.raises(config.ConfigError) as error:
        settings(tmp_path, **options)
    assert problem in str(error.value)
    assert QUESTION not in str(error.value) and ANSWER not in str(error.value)


def test_faq_precedes_documents_and_only_the_unmatched_question_goes_to_the_model(tmp_path, monkeypatch):
    cfg = settings(tmp_path, default_knowledge="manual",
                   knowledge={"manual": dict(database="local.sqlite", sources=["manual.md"])})
    prepare = Mock(side_effect=lambda kb, text, *a: ("manual", "excerpt for " + text))
    monkeypatch.setattr(knowledge, "prepare", prepare)
    chat = Mock(return_value="Generated.")
    with worker(cfg, chat) as w:
        assert take(w) == "new" and w.answer_next() and w.deliver_next()
        assert w.rt.send.call_args.args[1] == ANSWER
        prepare.assert_not_called()
        chat.assert_not_called()
        assert take(w, "Where?", "2"*32) == "new" and w.answer_next() and w.deliver_next()
        assert prepare.call_args.args[1] == "Where?"
        assert chat.call_args.args[2:4] == (cfg.system + "\n\nmanual", "excerpt for Where?")
        assert w.rt.send.call_args.args[1] == "Generated."


def test_faq_precedes_parallel_routing_but_an_unmatched_question_still_routes(tmp_path):
    routing = dict(router=dict(enabled=True, model="selector", fallback="basic"),
                   profiles={"basic": dict(description="simple"), "deep": dict(description="other")})
    with pytest.raises(config.ConfigError, match="faq_only cannot be combined with router.enabled"):
        settings(tmp_path, faq_only=True, **routing)
    cfg = settings(tmp_path, model_parallel=2, **routing)
    with worker(cfg) as w:
        w.router.answer = Mock(return_value="Routed.")
        assert take(w, "ÅPNINGSTIDER?") == "new" and w.answer_next() and w.deliver_next()
        assert w.rt.send.call_args.args[1] == ANSWER
        w.router.answer.assert_not_called()
        assert w._pool is None
        assert take(w, "Almost?", "2"*32) == "new" and w.answer_next()
        w.pick_up()
        w.router.answer.assert_called_once_with("Almost?", w.chat)
        assert w.deliver_next() and w.rt.send.call_args.args[1] == "Routed."


def test_faq_only_never_starts_sync_and_reports_an_actual_miss_even_if_words_coincide(tmp_path, monkeypatch):
    docs = dict(manual=dict(database="local.sqlite", sources=["manual.md"], sync_hours=1))
    with pytest.raises(config.ConfigError, match="faq_only cannot be combined with default_knowledge"):
        settings(tmp_path, faq_only=True, knowledge=docs, default_knowledge="manual")
    monkeypatch.setattr(knowledge, "Refresher", lambda *args: pytest.fail("Unexpected document sync"))
    cfg = settings(tmp_path, faq_only=True, knowledge=docs, model_info=True, faq=[dict(ENTRY, answer=faq.MISSING)])
    with worker(cfg) as w:
        for index, (text, source) in enumerate([(QUESTION, "faq"), ("Other", "missing")]):
            assert take(w, text, str(index)*32) == "new" and w.answer_next() and w.deliver_next()
            sent = w.rt.send.call_args
            spec = sent.kwargs["data"]["ollama"]
            assert sent.args[1] == faq.MISSING and spec["source"] == source and "model" not in spec


@pytest.mark.parametrize("door", [False, True])
def test_english_miss_survives_restart_and_only_new_questions_switch_language(tmp_path, door):
    cfg = settings(tmp_path, open=door, faq_only=True, faq_language="en", model_info=True,
                   faq=[dict(ENTRY, answer=faq.MISSING_EN)])
    with worker(cfg) as w:
        assert take(w, "Other", door=door) == "new" and w.answer_next()
    with worker(replace(cfg, faq_language="nb")) as w:
        for index, (question, answer, source) in enumerate([
            (None, faq.MISSING_EN, "missing"),
            (QUESTION, faq.MISSING_EN, "faq"),
            ("Other", faq.MISSING, "missing"),
        ]):
            if question is not None:
                assert take(w, question, str(index + 1)*32, door=door) == "new" and w.answer_next()
            assert w.deliver_next()
            if door:
                payload = w.door.send.call_args.args[2]
                text, spec = payload["text"], payload["data"]["ollama"]
            else:
                sent = w.rt.send.call_args
                text, spec = sent.args[1], sent.kwargs["data"]["ollama"]
            assert text == answer and spec["source"] == source and "model" not in spec


@pytest.mark.parametrize("door", [False, True])
def test_restart_preserves_complete_reply_even_if_room_shrinks_and_faq_changes(tmp_path, door):
    cfg = settings(tmp_path, open=door, open_daily_per_key=1)
    with worker(cfg) as w:
        assert take(w, door=door) == "new" and w.answer_next()
        if door:
            assert take(w, rid="2"*32, door=True) == "quota_key"
    with worker(replace(cfg, faq=(), max_answer_bytes=16)) as w:
        assert w.deliver_next()
        assert w.jobs._row(PEER, RID)["state"] == "failed"
        w.rt.send.assert_not_called()
        if door:
            w.door.send.assert_not_called()
    with worker(cfg) as w:
        assert take(w, door=door) == "resend" and w.deliver_next()
        if door:
            assert w.door.send.call_args.args[2]["text"] == ANSWER
        else:
            assert w.rt.send.call_args.args[1] == ANSWER


def test_metered_faq_and_missing_notice_are_free_and_carry_no_receipt(tmp_path):
    cfg = settings(tmp_path, faq_only=True, **METER)
    with worker(cfg) as w:
        for index, (text, reply) in enumerate([(QUESTION, ANSWER), ("Other", faq.MISSING)]):
            assert take(w, text, str(index)*32) == "new" and w.answer_next() and w.deliver_next()
            sent = w.rt.send.call_args
            assert sent.args[1] == reply and "receipt" not in sent.kwargs["data"]["ollama"]
        usage, = ledger.admin(cfg, "usage")["customers"]
        assert (usage["answers"], usage["today"], usage["input_remaining"], usage["output_remaining"]) == (0, 0, 15, 8)


def test_metered_faq_still_checks_revocation_expired_ids_and_daily_limit(tmp_path):
    cfg = settings(tmp_path, **METER)

    def generate(*args):
        model.record_usage(cfg.model, {"prompt_eval_count": 5, "eval_count": 2})
        return "Generated."

    with worker(cfg, generate) as w:
        assert take(w, "Other") == "new" and w.answer_next() and w.deliver_next()
        assert w.jobs.prune(-1) == 1
        for rid, code in [(RID, "meter_expired"), ("2"*32, "meter_daily")]:
            assert take(w, rid=rid) == "new" and w.answer_next() and w.deliver_next()
            assert w.rt.send.call_args.kwargs["data"]["ollama"]["code"] == code
        assert take(w, rid="3"*32) == "new"
    with worker(replace(cfg, allowed_keys=(Keys.generate().public,), customers=())) as w:
        assert w.answer_next() and not w.deliver_next()
        assert w.jobs._row(PEER, "3"*32)["note"] == "not_allowed"

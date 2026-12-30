"""Opt-in answer details survive queueing, without changing billing or consuming text space."""

from concurrent.futures import wait
from dataclasses import replace
import sqlite3
from types import SimpleNamespace

import pytest

from test_ollama_metering import A, RID, setup, summary, take
from aamio_ollama import knowledge, model, protocol, routing
from aamio_ollama.config import ConfigError, Knowledge, Profile, Router, parse


def details(spec):
    return {k: spec[k] for k in ("source", "model") if k in spec}


def test_disclosure_is_explicit_and_boolean():
    options = {"home": "home", "model": "a"}
    assert parse(options).model_info is False
    assert parse(dict(options, model_info=True)).model_info is True
    with pytest.raises(ConfigError):
        parse(dict(options, model_info=1))


@pytest.mark.parametrize("enabled", [False, True])
def test_saved_direct_answer_cannot_disclose_retroactively_or_after_opt_out(setup, enabled):
    make, rt, cfg, calls, _ = setup
    cfg = replace(cfg, metering=False, receipts=False, model_info=enabled)
    with make(cfg) as w:
        assert take(w) == "new" and w.answer_next()
    with make(replace(cfg, model="new:2b")) as w:
        assert w.deliver_next()
        assert details(rt.rows[-1][2]) == ({"source": "model", "model": cfg.model} if enabled else {})
    with make(replace(cfg, model_info=not enabled)) as w:
        assert take(w) == "resend" and w.deliver_next()
        assert details(rt.rows[-1][2]) == {}
    assert calls == ["question"]


def test_old_queue_answer_has_no_inferred_model(setup):
    make, rt, cfg, _, _ = setup
    with make() as w:
        take(w)
        w.jobs.answered(w.jobs.claim_question(), "old answer")
    with sqlite3.connect(cfg.jobs_path) as db:
        columns = ", ".join(r[1] for r in db.execute("PRAGMA table_info(jobs)")
                            if r[1] not in ("answer_source", "answer_model"))
        db.execute("CREATE TABLE old AS SELECT %s FROM jobs" % columns)
        db.execute("DROP TABLE jobs")
        db.execute("ALTER TABLE old RENAME TO jobs")
    with make(replace(cfg, model_info=True)) as w:
        assert w.deliver_next()
    assert rt.rows[-1][1] == "old answer" and not details(rt.rows[-1][2])


def test_metered_room_prefers_text_and_receipt_then_resends_same_generation(setup):
    make, rt, cfg, calls, _ = setup
    cfg = replace(cfg, model_info=True)
    with make(cfg) as w:
        assert take(w) == "new" and w.answer_next() and w.deliver_next()
        spec = rt.rows[-1][2]
        assert details(spec) == {"source": "model", "model": cfg.model}
        # An inconsistent optional field cannot override the signed receipt.
        reply = protocol.with_receipt(dict(kind="answer", id=RID), dict(spec, model="other"),
                                      rt.keys.public, A, "question")
        assert not details(reply) and reply["receipt"] == spec["receipt"]
        data = protocol.reply_data(RID)
        data["ollama"]["receipt"] = spec["receipt"]
        limit = 2000 - w._room(data, 2000) + 16
    with make(cfg) as w:
        w._delivery_route = lambda peer: (None, limit)
        assert take(w) == "resend" and w.deliver_next()
        assert rt.rows[-1][1] == "answer"
        assert rt.rows[-1][2] == data["ollama"]
    assert len(calls) == summary(cfg)["answers"] == 1


def routed(cfg):
    fast = Profile("fast", "short", "small:1b", None, 80, (11434,), 2)
    deep = replace(fast, name="deep", model="local/large:8b", ollama_ports=(11435,))
    return replace(cfg, metering=False, receipts=False, model_info=True, profiles=(fast, deep),
                   router=Router(enabled=True, model="private-selector", fallback="fast"))


def test_parallel_routing_reports_actual_selection_including_fallback(setup, monkeypatch):
    make, rt, cfg, _, _ = setup
    cfg = replace(routed(cfg), model_parallel=2)
    monkeypatch.setattr(routing, "decide", lambda *args: "deep")
    monkeypatch.setattr(model, "where", lambda *args, **kwargs: None)
    with make(cfg) as w:
        assert take(w) == "new" and w.answer_next()
        wait(w._pending, timeout=5)
        assert w._collect()

        def down(port, *args, **kwargs):
            if port == 11435:
                raise model.ModelError("no_model", "gone", False)

        monkeypatch.setattr(model, "where", down)
        assert take(w, rid="2" * 32) == "new" and w.answer_next()
        wait(w._pending, timeout=5)
        assert w._collect() and w.deliver_next() and w.deliver_next()
    assert {spec["id"]: details(spec) for _, _, spec, _ in rt.rows} == {
        RID: {"source": "model", "model": "local/large:8b"},
        "2" * 32: {"source": "model", "model": "small:1b"},
    }


@pytest.mark.parametrize("hit", [False, True])
@pytest.mark.parametrize("use_router", [False, True])
def test_open_documents_and_missing_without_disclosing_embedding_model(setup, monkeypatch, hit, use_router):
    make, _, cfg, calls, _ = setup
    kb = Knowledge("manual", "private", (), missing="missing")
    cfg = replace(cfg, knowledge=(kb,), default_knowledge=kb.name, model_info=True)
    if use_router:
        cfg = routed(cfg)
        cfg = replace(cfg, profiles=(cfg.profiles[0], replace(cfg.profiles[1], knowledge=kb.name)))
        monkeypatch.setattr(routing, "decide", lambda *args: "deep")
        monkeypatch.setattr(model, "where", lambda *args, **kwargs: None)
    monkeypatch.setattr(knowledge, "prepare", lambda *args: ("rules", "context") if hit else None)
    messages = []
    with make(cfg) as w:
        w.door = SimpleNamespace(tend=lambda: None, close=lambda: None,
                                 send=lambda to, key, body: (messages.append(body) or "stored", "sent"))
        assert take(w, via="door") == "new" and w.answer_next() and w.deliver_next()
    name = "local/large:8b" if use_router else cfg.model
    assert details(messages[0]["data"]["ollama"]) == ({"source": "documents", "model": name} if hit
                                                       else {"source": "missing"})
    assert calls == (["context"] if hit else [])


@pytest.mark.parametrize("fields, expected", [
    ({"source": "faq"}, {"source": "faq"}),
    ({"source": "missing"}, {"source": "missing"}),
    ({"source": "documents", "model": "registry:123/org/test:8b"},
     {"source": "documents", "model": "registry:123/org/test:8b"}),
    ({}, {}), ({"source": "faq", "model": "invented"}, {}), ({"model": "invented"}, {}),
    ({"source": "model", "model": "x" * 257}, {}), ({"source": ["model"]}, {}),
    ({"source": "model", "model": "m\x1b[2J"}, {}), ({"source": "model", "model": "\ud800"}, {}),
    ({"source": "model", "model": "dir/../test"}, {}), ({"source": "model", "model": "m:tag:other"}, {}),
    ({"source": "documents", "model": {}}, {}), ({"source": "internal"}, {}),
])
def test_only_valid_optional_fields_reach_json(fields, expected):
    data = protocol.reply_data(RID)
    data["ollama"].update(fields)
    entry = dict(verified=True, from_key=A, body=dict(text="answer", data=data))
    reply = protocol.parse_reply(entry, A, RID)
    assert reply["text"] == "answer" and details(reply) == expected
    data["ollama"]["kind"] = "error"
    assert not details(protocol.parse_reply(entry, A, RID))

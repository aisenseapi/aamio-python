"""The same local selection, validation and preview in both launch modes."""
import json
from pathlib import Path
import sys
import tomllib

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs/ollama/src"))

from aamio.crypto import Keys
from aamio_ollama import config, faq, knowledge, model, share


@pytest.fixture
def ollama(monkeypatch):
    calls = []

    def answer(port, method, path, data, timeout):
        assert port == 11434
        calls.append((method, path, data))
        if path == "/api/tags":
            names = ["small:1b", "large:4b", "remote", "embeddinggemma:latest", "x:cloud", "vector:latest"]
            response = {"models": [{"name": tag, "digest": "d" * 64} for tag in names]}
        elif path == "/api/show":
            response = dict(details={"format": "gguf", "family": "test", "parent_model": "C:/private/blob.gguf"},
                            capabilities=["embedding" if data["model"] == "vector:latest" else "completion"],
                            model_info={"general.architecture": "test", "extra": "private"}, system="private")
            if data["model"] == "remote":
                response["remote_host"] = "cloud"
        elif path == "/api/chat":
            response = dict(model=data["model"], message={"role": "assistant", "content": "OK"}, done=True)
        else:
            pytest.fail(path)
        return 200, json.dumps(response).encode()

    monkeypatch.setattr(model, "_call", answer)
    return calls


def test_local_names_and_limited_metadata(ollama):
    assert share.installed() == ["small:1b", "large:4b"]
    info = share.facts("small:1b")
    assert info["family"] == info["architecture"] == "test"
    assert info["parent"] == "" and "private" not in str(info)
    assert info["digest"] == "d" * 64
    assert all(call[1] in ("/api/tags", "/api/show") for call in ollama)


@pytest.mark.parametrize("name", ["remote", "x:cloud", "embeddinggemma:latest", "vector:latest",
                                 "https://example.org", "unknown", "x\nopen=true", "../x", "x" * 129])
def test_unavailable_or_remote_cannot_receive_preview(ollama, name):
    with pytest.raises(share.ShareInput):
        share.preview(dict(model=name), "private")
    assert not any(call[1] == "/api/chat" or "private" in str(call) for call in ollama)


def test_preview_only_exact_answer_before_selection(ollama):
    draft = dict(model="small:1b", second="large:4b", threshold=4, document="unavailable",
                 approved=[dict(question="Long enough", answer="exact")])
    assert share.preview(draft, "LONG   ENOUGH") == dict(answer="exact", source="faq")
    assert not ollama


@pytest.mark.parametrize("q,expected", [("  abc  ", "small:1b"), ("æøå", "small:1b"), ("æøåa", "large:4b")])
def test_preview_actual_model_and_length_rule(ollama, q, expected):
    draft = dict(model="small:1b", second="large:4b", threshold=4)
    assert share.preview(draft, q) == dict(answer="OK", model=expected, source="model")
    assert [data["model"] for method, path, data in ollama if path == "/api/chat"] == [expected]
    assert all(path != "/v1/systemone" for method, path, data in ollama)


def test_document_and_router_keep_the_same_index(ollama, monkeypatch):
    files = []

    def sync(kb):
        source = Path(kb.sources[0])
        assert source.read_text(encoding="utf-8") == "# Title\nText"
        files.append(source)

    monkeypatch.setattr(knowledge, "sync", sync)
    monkeypatch.setattr(knowledge, "prepare", lambda *a, **kw: ("read", "passage"))
    draft = dict(model="small:1b", second="large:4b", threshold=4, document="# Title\nText")
    for q, expected in [("abc", "small:1b"), ("abcd", "large:4b")]:
        assert share.preview(draft, q) == dict(answer="OK", model=expected, source="documents")
    monkeypatch.setattr(knowledge, "prepare", lambda *a, **kw: None)
    assert share.preview(draft, "abcd") == dict(answer=faq.MISSING, source="missing")
    assert len(files) == 3 and all(not p.parent.exists() for p in files)


def test_review_rejects_other_fields_and_control_flow(ollama):
    direct = dict(key=Keys.generate().public, model="small:1b")
    for bad in (dict(unknown=True), dict(host="http://example.org"), dict(open=True),
                dict(consent=True, open=True), dict(meter=True, input=True), dict(second="small:1b"),
                dict(second="large:4b", threshold=0), dict(info=True, owner={"source": "a\nb"}),
                dict(only=True), dict(document="a" * 16001), dict(key="a" * 43)):
        with pytest.raises(share.ShareInput):
            share.build({**direct, **bad})


def test_private_declaration_does_not_go_in_public_greeting(ollama):
    draft = dict(model="small:1b", info=True, owner={"maker": "Local Owner"}, key=Keys.generate().public)
    cfg, content, document, info = share.build(draft)
    assert "Local Owner" not in content and info["maker"] == "Local Owner"
    assert cfg.model_info and not cfg.open and not cfg.poke
    assert cfg.allowed_keys == (draft["key"],)


def test_open_declaration_is_optional_and_bounded(ollama):
    draft = dict(model="small:1b", second="large:4b", open=True, consent=True)
    cfg, content, _, details = share.build(draft)
    assert cfg.poke_greeting == "no comment" and not details and "model_info" not in content
    cfg, _, _, details = share.build(dict(draft, info=True, owner={"base": "optional"}))
    assert json.loads(cfg.poke_greeting.split(" ", 1)[1]) == details
    assert details["base"] == "optional" and details["second"] == "large:4b"
    with pytest.raises(share.ShareInput, match="1000"):
        share.build(dict(draft, info=True, owner={k: "ø" * 120 for k in share.OWNER}))


def test_length_rule_never_silently_disables_configured_selector(ollama):
    draft = dict(model="small:1b", second="large:4b", open=True, consent=True)
    _, text, _, _ = share.build(draft)
    raw = tomllib.loads(text)
    raw["router"]["model"] = "selector"
    with pytest.raises(config.ConfigError):
        config.parse(raw)
    del raw["router"]["model"]
    raw["profiles"]["extra"] = raw["profiles"]["long"].copy()
    with pytest.raises(config.ConfigError):
        config.parse(raw)

"""Configuration for opt-in document lookup. Parsing performs no source reads or model calls."""

import socket
import sys
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio_ollama.config import ConfigError, Knowledge, load, parse


def settings(**overrides):
    index = dict(database="docs.sqlite", sources=["manual.md"])
    index.update(overrides)
    return dict(home="worker", model="local", knowledge={"docs": index})


def routed():
    return dict(settings(), router=dict(enabled=True, model="selector", fallback="fast"),
                profiles=dict(fast=dict(description="General"), help=dict(description="Help", knowledge="docs")))


def test_declaring_an_index_does_not_enable_it_and_disabling_a_router_deactivates_the_profiles():
    single = parse(dict(home="worker", model="local"))
    assert single.knowledge == single.active_knowledge == () and single.default_knowledge is None
    prepared = parse(settings(sync_hours=1))
    assert len(prepared.knowledge) == 1 and prepared.active_knowledge == ()
    raw = routed()
    raw["profiles"]["fast"]["knowledge"] = "docs"
    cfg = parse(raw)
    assert cfg.default_knowledge is None and cfg.active_knowledge == cfg.knowledge and len(cfg.active_knowledge) == 1
    raw["router"]["enabled"] = False
    assert parse(raw).active_knowledge == ()
    raw["default_knowledge"] = "docs"
    assert parse(raw).active_knowledge == cfg.knowledge


def test_single_model_defaults_use_the_toml_directory_and_local_ollama_port(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args: pytest.fail("DNS while loading configuration"))
    path = tmp_path / "partner.toml"
    path.write_text('''home = "home"
model = "small"
ollama_port = 11510
default_knowledge = "docs"

[knowledge.docs]
database = "data/index.sqlite3"
sources = ["public/index.htm", "public/page.html", "info.txt", "https://example.org/reference", "guide.md"]
''', encoding="utf8")
    cfg = load(path)
    assert cfg.default_knowledge == "docs"
    kb, = cfg.active_knowledge
    assert kb.sources == (str(tmp_path / "public/index.htm"), str(tmp_path / "public/page.html"),
                          str(tmp_path / "info.txt"), "https://example.org/reference", str(tmp_path / "guide.md"))
    assert kb == Knowledge("docs", str(tmp_path / "data/index.sqlite3"), kb.sources, ollama_port=11510)
    assert (kb.top_k, kb.min_score, kb.max_context_bytes, kb.sync_hours) == (3, 0.45, 4800, 0)
    assert kb.embedding_model == "embeddinggemma" and kb.keywords == ()
    assert kb.document_prefix == kb.question_prefix == "" and kb.missing
    assert list(tmp_path.iterdir()) == [path]
    with pytest.raises(FrozenInstanceError):
        kb.top_k = 1


def test_profile_uses_only_its_bound_index_and_inherits_the_named_embedding_instance(tmp_path):
    raw = routed()
    raw["instances"] = {"embedder": {"port": 11512, "device": "cpu"}}
    raw["knowledge"]["docs"].update(instance="embedder", embedding_model="local:v1", top_k=5, min_score=-1,
                                     keywords=[" Aamio ", "Q & A"], max_context_bytes=16000, sync_hours=8760,
                                     document_prefix="title: ", question_prefix="search: ", missing="Ikke dokumentert.")
    raw["knowledge"]["other"] = dict(database="other.db", sources=["guide.md"], ollama_port=1)
    cfg = parse(raw, str(tmp_path / "partner.toml"))
    assert [p.knowledge for p in cfg.profiles] == [None, "docs"]
    first, second = cfg.knowledge
    assert cfg.active_knowledge == (first,)
    assert (first.embedding_model, first.ollama_port) == ("local:v1", 11512)
    assert (first.top_k, first.min_score, first.max_context_bytes, first.sync_hours) == (5, -1.0, 16000, 8760)
    assert (first.document_prefix, first.question_prefix) == ("title: ", "search: ")
    assert first.keywords == ("Aamio", "Q & A") and first.missing == "Ikke dokumentert."
    assert second.ollama_port == 1


@pytest.mark.parametrize("key,value", [
    ("database", ""), ("database", "https://example.org/docs.db"), ("database", "file:data.db"),
    ("database", "jobs.doc"), ("database", r"\\server\share\info.db"), ("database", "bad\0.db"),
    ("sources", []), ("sources", [True]), ("sources", {}), ("sources", [""]), ("sources", ["*.md"]),
    ("sources", ["a.txt", "./a.txt"]), ("sources", ["a.py"]), ("sources", ["http://example.org/source.md"]),
    ("sources", ["https://example.org/docs?token=secret"]), ("sources", ["https://user:secret@example.org"]),
    ("sources", ["https://example.org/file#secret"]), ("sources", ["https://127.0.0.1/secret"]),
    ("sources", ["https://[::1]/secret"]), ("sources", ["file:///secret.md"]),
    ("keywords", True), ("keywords", "topic"), ("keywords", [7]), ("keywords", [" "]),
    ("keywords", ["Ask", "ask"]), ("instance", "missing"), ("instance", []),
    ("embedding_model", []), ("embedding_model", " "), ("embedding_model", "m:cloud"), ("embedding_model", "m:2b-CLOUD"),
    ("missing", ""), ("missing", {"key": "value"}), ("question_prefix", 1), ("document_prefix", True),
    ("top_k", 0), ("top_k", 6), ("top_k", True), ("top_k", 3.0),
    ("min_score", -1.01), ("min_score", float("nan")), ("min_score", 1.01), ("min_score", False),
    ("sync_hours", -1), ("sync_hours", 8761), ("sync_hours", 1.0),
    ("max_context_bytes", 511), ("max_context_bytes", 16001), ("max_context_bytes", []),
    ("ollama_port", 65536), ("ollama_port", 0), ("ollama_port", True), ("topk", 2),
])
def test_malformed_knowledge_settings_fail_early_without_printing_source_text(key, value):
    with pytest.raises(ConfigError) as caught:
        parse(settings(**{key: value}))
    assert "knowledge.docs." + key in str(caught.value)
    assert "secret" not in str(caught.value)


def test_index_and_port_conflicts_are_refused_together():
    raw = settings(instance="embed", ollama_port=11221, database="worker/ollama/jobs.sqlite3")
    raw["instances"] = {"embed": {"port": 11221}}
    with pytest.raises(ConfigError) as error:
        parse(raw)
    assert "knowledge.docs.database" in str(error.value) and "either instance or ollama_port" in str(error.value)
    raw = settings()
    raw["knowledge"]["other"] = dict(database="tmp/../docs.sqlite", sources=["guide.md"])
    with pytest.raises(ConfigError, match="knowledge.other.database"):
        parse(raw)
    with pytest.raises(ConfigError, match="knowledge.docs.database"):
        parse(settings(), "docs.sqlite")
    with pytest.raises(ConfigError, match="configuration file"):
        parse(settings(), "manual.md")


def test_missing_or_ambiguous_knowledge_references_never_degrade_silently():
    raw = routed()
    raw["default_knowledge"] = "docs"
    with pytest.raises(ConfigError, match="default_knowledge"):
        parse(raw)
    raw["profiles"]["help"]["knowledge"] = "missing"
    del raw["knowledge"]
    with pytest.raises(ConfigError) as error:
        parse(raw)
    assert "profiles.help.knowledge" in str(error.value) and "default_knowledge" in str(error.value)
    with pytest.raises(ConfigError, match="default_knowledge"):
        parse(dict(home="home", model="answer", default_knowledge="unknown"))
    with pytest.raises(ConfigError, match="model must be local"):
        parse(dict(settings(), model="answer:cloud", default_knowledge="docs"))


@pytest.mark.parametrize("table", [False, 0, [], {"docs": []}, {"docs": {}}, {"docs": {"sources": ["a.md"]}},
                                    {"docs": {"database": "k.db"}}, {"bad name": dict(database="d.db", sources=["a.md"])}])
def test_knowledge_tables_are_typed_and_named(table):
    with pytest.raises(ConfigError, match="knowledge"):
        parse(dict(settings(), knowledge=table))

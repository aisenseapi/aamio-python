"""Setup and document maintenance must work offline without access to the bot's home, inbox or queue."""

import json
import os
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio_ollama import cli, documents, knowledge, model
from aamio_ollama.config import load


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected I/O while configuring or checking an index")

    monkeypatch.setattr(cli, "Runtime", forbidden)
    monkeypatch.setattr(cli, "Jobs", forbidden)
    monkeypatch.setattr(model, "_call", forbidden)
    monkeypatch.setattr(documents, "read", forbidden)
    return tmp_path / "partner.toml"


def init(path, *extra):
    return cli.main(["init", "--config", str(path), "--home", "private", "--model", "test:1b", *extra])


def index(path, operation, *extra):
    return cli.main(["knowledge", operation, "--config", str(path), *extra])


def test_noninteractive_init_neither_opens_the_bot_nor_overwrites_the_file(isolated, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("prompted"))
    assert init(isolated) == 0
    before = isolated.read_bytes()
    config = load(isolated)
    assert not config.open and not config.poke and not config.allow_https and not config.allowed_keys
    assert not config.knowledge and config.default_knowledge is None
    assert config.home == str(isolated.parent / "private") and config.model == "test:1b"
    assert init(isolated, "--source", "guide.md") == 2
    assert cli.main(["init", "--config", str(isolated)]) == 2
    assert isolated.read_bytes() == before and list(isolated.parent.iterdir()) == [isolated]
    if os.name == "posix":
        assert stat.S_IMODE(isolated.stat().st_mode) == 0o600


@pytest.mark.parametrize("source", ["", "første guide.md"])
def test_wizard_asks_before_enabling_lookup_and_quotes_toml(source, isolated, monkeypatch):
    answers = iter(["norsk æøå", 'local"quoted', source])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    monkeypatch.chdir(isolated.parent)
    assert cli.main(["init"]) == 0
    config = load(isolated)
    assert config.model == 'local"quoted'
    assert config.home == str(isolated.parent / "norsk æøå")
    assert bool(config.active_knowledge) == bool(source)
    if source:
        assert config.active_knowledge[0].sources == (str(isolated.parent / source),)


def test_invalid_or_cancelled_init_does_not_create_anything(isolated, monkeypatch, capsys):
    def cancelled(prompt):
        raise EOFError

    monkeypatch.setattr("builtins.input", cancelled)
    assert cli.main(["init", "--config", str(isolated)]) == 2
    assert cli.main(["init", "--config", str(isolated), "--home", "private", "--model", "m:cloud"]) == 2
    assert init(isolated, "--source", "https://user:secret@example.org/doc") == 2
    assert init(isolated, "--source", "http://127.0.0.1/private.txt") == 2
    assert "secret" not in capsys.readouterr().err
    assert not list(isolated.parent.iterdir())


def test_initial_sync_and_status_use_the_same_local_index_without_printing_content(isolated, monkeypatch, capsys):
    assert init(isolated, "--source", "guide.md", "--source", "https://example.org/guide") == 0
    capsys.readouterr()
    assert index(isolated, "status") == 1
    assert not json.loads(capsys.readouterr().out)["docs"]["ready"]
    assert list(isolated.parent.iterdir()) == [isolated]
    config = load(isolated)
    kb, = config.active_knowledge
    assert kb.name == config.default_knowledge == "docs"
    assert kb.database == str(isolated.parent / "knowledge.sqlite")
    assert kb.sources == (str(isolated.parent / "guide.md"), "https://example.org/guide")
    with monkeypatch.context() as mock:
        mock.setattr(documents, "read", lambda source: [("title", "private text")])
        mock.setattr(knowledge, "_local_digest", lambda *args: "a" * 64)
        mock.setattr(knowledge, "_embed", lambda *args: [(1.0, 0.0)])
        assert index(isolated, "sync") == 0
    report = capsys.readouterr().out
    assert "private text" not in report and "example.org" not in report
    result = json.loads(report)["docs"]
    assert result["ready"] and result["embedded"] == 1 and result["sources"] == 2
    assert index(isolated, "status", "--name", "docs") == 0
    report = capsys.readouterr().out
    assert "private text" not in report and json.loads(report)["docs"]["ready"]


def test_explicit_commands_see_all_collections_but_sync_only_requested_names(isolated, capsys, monkeypatch):
    assert index(isolated, "status") == 2
    assert init(isolated) == 0
    assert index(isolated, "sync") == 2
    with isolated.open("a", encoding="utf8") as file:
        for name in ("a", "b"):
            file.write('[knowledge.%s]\ndatabase = "%s.db"\nsources = ["readme.txt"]\n' % (name, name))
    calls = []
    monkeypatch.setattr(knowledge, "sync", lambda kb: calls.append(kb.name) or {"ready": kb.name == "a"})
    assert index(isolated, "sync", "--name", "c") == 2 and not calls
    capsys.readouterr()
    assert index(isolated, "sync", "--name", "a") == 0 and calls == ["a"]
    assert json.loads(capsys.readouterr().out) == {"a": {"ready": True}}
    assert index(isolated, "sync") == 1 and calls == ["a", "a", "b"]
    assert json.loads(capsys.readouterr().out) == {"a": {"ready": True}, "b": {"ready": False}}


@pytest.mark.parametrize("failure", [OSError("secret source"), RuntimeError("secret source"),
                                      model.ModelError("offline", "secret source", False)])
def test_sync_failure_returns_nonzero_without_echoing_a_provider_error(failure, isolated, capsys, monkeypatch):
    def broken(kb):
        raise failure

    monkeypatch.setattr(knowledge, "sync", broken)
    assert init(isolated, "--source", "source.md") == 0
    capsys.readouterr()
    assert index(isolated, "sync") == 1
    report = capsys.readouterr()
    assert "secret source" not in (report.out + report.err)
    assert not json.loads(report.out)["docs"]["ready"]


def test_missing_source_identifies_the_position_without_printing_the_path(isolated, capsys, monkeypatch):
    def unavailable(source):
        raise documents.DocumentError("details about private.txt")

    monkeypatch.setattr(documents, "read", unavailable)
    assert init(isolated, "--source", "private.txt") == 0
    capsys.readouterr()
    assert index(isolated, "sync") == 1
    report = capsys.readouterr()
    assert "private.txt" not in (report.out + report.err)
    assert "source 1" in json.loads(report.out)["docs"]["error"]


@pytest.mark.parametrize("ready", [True, False])
def test_doctor_only_checks_referenced_indexes_without_sync(isolated, monkeypatch, capsys, ready):
    assert init(isolated, "--source", "file.md") == 0
    with isolated.open("a", encoding="utf8") as file:
        file.write('[knowledge.later]\ndatabase = "later.sqlite"\nsources = ["later.md"]\n')
    seen = []
    monkeypatch.setattr(knowledge, "status", lambda kb: seen.append(kb.name) or {"ready": ready})
    monkeypatch.setattr(knowledge, "sync", lambda kb: pytest.fail("doctor attempted to sync"))
    monkeypatch.setattr(model, "installed", lambda port: ["test:1b"])
    monkeypatch.setattr(model, "where", lambda *a, **kw: None)
    assert cli.doctor(str(isolated), False) == 1  # The isolated fixture deliberately has no identity.
    assert seen == ["docs"]
    text = capsys.readouterr().out
    assert ("ok    knowledge docs" if ready else "!!    knowledge docs") in text

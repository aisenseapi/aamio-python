"""Real child process, config, identity, doctor and SQLite. No service or Ollama."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import stat
import subprocess
import sys
import threading

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio import storage
from aamio.crypto import Keys
from aamio.runtime import Runtime
from aamio_ollama import client, config, knowledge, share_session as share
from aamio_ollama.share import build
from aamio_ollama.share_language import using


BASE = 'home = "vert"\nmodel = "liten:1b"\n'
OPEN = BASE + 'open = true\npoke = true\npoke_greeting = "no comment"\n'
DOCS = '''default_knowledge = "docs"
[knowledge.docs]
database = "knowledge.sqlite"
sources = ["faq.md"]
embedding_model = "embeddinggemma"
'''
FAQ = "# Åpningstider\nVi åpner kl. 10."


def private(key):
    return BASE + f'allow_https = true\nallowed_keys = ["{key}"]\n'


# Run before the real entry point in the isolated child. Even if one of the
# doubles is missed, it cannot connect to a service, resolve a name or listen.
OFFLINE = """
import sys
def offline(event, args):
    if event in ("socket.connect", "socket.bind", "socket.getaddrinfo"):
        raise AssertionError("unexpected network call")
sys.addaudithook(offline)
from pathlib import Path
from unittest.mock import Mock
from aamio.runtime import Runtime
from aamio_ollama import knowledge, model
from aamio_ollama.worker import Worker

def inbox(rt):
    assert rt.archive_policy["mode"] == "off"
    assert len(rt.partners) == (0 if "open = true" in Path("partner.toml").read_text("utf-8") else 1)
Runtime.ensure_inbox = inbox
Runtime.start = lambda *args, **kwargs: None
def door(worker, rt):
    worker.jobs.doors = lambda: [True]
    return Mock()
Worker._door = door
Worker.run = lambda self, stop: stop.wait(30)
model.where = lambda *args, **kwargs: None
model.installed = lambda port: ["liten:1b", "stor:3b"]
def probe(port, name, *args, **kwargs):
    Path("probed-" + name.split(":")[0]).touch()
    return "ready"
model.chat = probe
knowledge._local_digest = lambda *args: "a" * 64
knowledge._embed = lambda item, texts, *args, **kwargs: [(1.0, 0.0) for _ in texts]
"""


@pytest.fixture
def child_stubs():
    return []


@pytest.fixture
def session(monkeypatch, tmp_path, child_stubs):
    popen = subprocess.Popen

    def launch(command, **options):
        assert command[-2] == "-c" and "share_session" in command[-1]
        command = [*command[:-1], "\n".join([OFFLINE, *child_stubs, command[-1]])]
        return popen(command, **options)

    monkeypatch.setattr(share.subprocess, "Popen", launch)
    monkeypatch.setattr(share, "START_TIMEOUT", 20)
    monkeypatch.delenv("AAMIO_BOARD", raising=False)
    monkeypatch.delenv("AAMIO_HOST", raising=False)
    monkeypatch.setenv("AAMIO_HOME", str(tmp_path / "unrelated"))
    obj = share.Session(tmp_path / "Mine delinger 'ø'")
    yield obj
    obj.close()
    assert not (tmp_path / "unrelated").exists()


def test_private_share_persists_isolated_home_and_index(session):
    assert session.status()["state"] == "idle" and not session.folder.exists()
    before = dict(os.environ)
    key = Keys.generate().public
    _, text, _, _ = build(dict(key=key, model="liten:1b", meter=True, document=FAQ), verify=False)
    result = session.start(text, FAQ)
    assert result == session.status() and result["running"] and result["state"] == "running"
    assert not result["open"] and not result["url"] and result["key"] != key
    folder = Path(result["folder"])
    assert folder.parent == session.folder and (folder / "probed-liten").exists()
    assert (folder / "faq.md").read_text("utf-8") == FAQ
    path = Path(result["config"])
    assert path.read_text("utf-8") == text
    if os.name != "nt":
        for item in (folder, path, folder / "faq.md"):
            assert stat.S_IMODE(item.stat().st_mode) & 0o077 == 0
    with pytest.raises(share.ShareError, match="allerede"):
        session.start(OPEN)
    assert session.status() == result
    stopped = session.stop()
    assert stopped["state"] == "stopped" and not stopped["error"]
    assert not session.stop()["running"]
    cfg = config.load(path)
    assert cfg.customers[0].key == key
    assert knowledge.status(cfg.active_knowledge[0])["ready"]
    assert storage.read_policy(cfg.home)["mode"] == "off"
    rt = Runtime(home=cfg.home)
    try:
        assert rt.keys.public == result["key"]
        assert rt.partner_by_key(key)["name"] == "kunde"
    finally:
        rt.close()
    assert dict(os.environ) == before
    second = session.start(OPEN)
    assert second["key"] != result["key"] and second["folder"] != result["folder"]
    assert second["url"] == client.poke_url(second["key"])
    assert path.read_text("utf-8") == text
    session.close()
    assert not session.status()["running"]
    with pytest.raises(share.ShareError):
        session.start(OPEN)


def test_custom_host_never_gets_public_url_and_faq_only_needs_no_ollama(session, monkeypatch, child_stubs):
    _, text, _, _ = build(dict(open=True, consent=True, only=True,
                               approved=[dict(question="Pris?", answer="50 kr")]), verify=False)
    monkeypatch.setenv("AAMIO_HOST", "http://127.0.0.1:4312")
    with pytest.raises(share.ShareError, match="BOARD"):
        session.start(text)
    assert not session.folder.exists()
    monkeypatch.setenv("AAMIO_BOARD", "http://127.0.0.1:4313")
    child_stubs.append("model.installed = model.where = model.chat = Mock(side_effect=AssertionError)")
    result = session.start(text)
    assert result["open"] and result["running"] and result["key"] and not result["url"]
    assert not (Path(result["folder"]) / "faq.md").exists()


def test_length_routing_probes_both_models(session):
    _, text, doc, _ = build(dict(model="liten:1b", second="stor:3b", threshold=200,
                                 open=True, consent=True, document=FAQ), verify=False)
    folder = Path(session.start(text, doc)["folder"])
    assert (folder / "probed-liten").exists() and (folder / "probed-stor").exists()


@pytest.mark.parametrize("text,document", [
    ("broken", ""), (BASE, ""), (BASE + "open = true", ""), (OPEN.replace("vert", "../outside"), ""),
    (OPEN + DOCS, ""), (OPEN, FAQ), (OPEN + DOCS.replace("faq.md", "https://example.org/doc.md"), FAQ),
    (OPEN + DOCS.replace("knowledge.sqlite", "../knowledge.sqlite"), FAQ),
])
def test_invalid_settings_leave_no_folder(session, text, document):
    with pytest.raises(share.ShareError):
        session.start(text, document)
    assert not session.folder.exists()


def test_no_mixed_or_ambiguous_access(session):
    one, two = Keys.generate().public, Keys.generate().public
    for text in (private(one).replace("true", "false"), private(one) + "open = true\npoke = true",
                 private(one).replace("]", f', "{two}"]')):
        with pytest.raises(share.ShareError):
            session.start(text)
    assert not session.folder.exists()


@pytest.mark.parametrize("stub", [
    'Runtime.ensure_inbox = Mock(side_effect=RuntimeError("SENSITIVE"))',
    'model.chat = Mock(side_effect=RuntimeError("SENSITIVE"))',
    'Worker.open = Mock(side_effect=RuntimeError("SENSITIVE"))',
    'Worker._door = lambda self, rt: Mock()',
    'print("SENSITIVE", flush=True); raise SystemExit(1)',
])
def test_failed_start_is_reaped_and_redacted(session, child_stubs, stub):
    child_stubs.append(stub)
    with pytest.raises(share.ShareError, match="doctor --config partner.toml --probe") as caught:
        session.start(OPEN)
    state = session.status()
    assert state["state"] == "failed" and not state["running"]
    assert not state["url"] and not state["key"] and session._process is None
    assert "SENSITIVE" not in str(state) + str(caught.value)
    assert Path(state["config"]).exists()


def test_failure_stage_is_translated_for_each_view_without_exposing_child_text(session, child_stubs):
    child_stubs.append('Runtime.ensure_inbox = Mock(side_effect=RuntimeError("SENSITIVE"))')
    with using("en"):
        with pytest.raises(share.ShareError, match="Could not create the inbox") as caught:
            session.start(OPEN)
        assert session.status()["error"] == str(caught.value)
        assert "Run aamio-ollama doctor --config partner.toml --probe" in str(caught.value)
    assert "Kunne ikke opprette innboksen" in session.status()["error"]
    assert "SENSITIVE" not in str(session.status()) + str(caught.value)


def test_stop_cancels_a_pending_start_without_taking_over_another_session(session, monkeypatch, child_stubs):
    waiting = threading.Event()
    ready = share._ready

    def observe(process):
        waiting.set()
        return ready(process)

    monkeypatch.setattr(share, "_ready", observe)
    child_stubs.append("sys.stdin.buffer.read(1); raise SystemExit(0)")
    with ThreadPoolExecutor() as pool:
        result = pool.submit(session.start, OPEN)
        assert waiting.wait(5)
        assert session.status()["state"] == "starting"
        with pytest.raises(share.ShareError, match="allerede"):
            session.start(OPEN)
        assert session.stop()["state"] == "stopped"
        with pytest.raises(share.ShareError, match="avbrutt"):
            result.result(timeout=10)
    assert not session.status()["running"]


def test_unexpected_exit_and_timeout_are_not_reported_as_running(session, monkeypatch, child_stubs):
    session.start(OPEN)
    child = session._process
    child.terminate()
    child.wait(timeout=5)
    assert session.status()["state"] == "failed" and not session.status()["running"]
    monkeypatch.setattr(share, "START_TIMEOUT", 0)
    monkeypatch.setattr(share, "STOP_TIMEOUT", 0.1)
    child_stubs.append("import time; time.sleep(30)")
    with pytest.raises(share.ShareError, match="lang tid"):
        session.start(OPEN)
    assert session.status()["state"] == "failed" and session._process is None

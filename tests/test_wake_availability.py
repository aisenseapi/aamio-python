"""Wake availability as seen by the released home monitor. No real board or model."""
import json
from pathlib import Path
import threading
import time

import pytest

from aamio import local_status as status, wake
from aamio.runtime import Runtime
from aamio_monitor.cli import main as monitor_cli
from test_wake_webhook import enqueue, grok, hook, routine


@pytest.fixture
def server(tmp_path, monkeypatch):
    # These are serve's two real threads. Only the stream is a local stand-in.
    rt = Runtime(home=str(tmp_path / "home"), host="https://fake.test", archive=False)
    ready = threading.Event()

    def stream(stop, on_poke):
        rt.pokes.board_ready = True
        ready.set()
        stop.wait(10)
        return ("stopped",)

    monkeypatch.setattr(rt.pokes, "_stream_once", stream)
    monitor = status.Monitor(rt)
    monitor.sample()

    def start(config):
        if config:
            rt._save_json(wake.CONFIG, dict(config, enabled=True))
        rt._start_pokes()
        assert ready.wait(3)
        return rt.__dict__.get("_wake_service")

    try:
        yield rt, monitor, start
    finally:
        rt.stop.set()
        if getattr(rt, "poke_listener", None):
            rt.poke_listener.join(3)
        rt.release()


def read(rt, monitor, capsys, expected):
    monitor.sample()
    snapshot = status.read_status(rt.home)
    assert snapshot["state"] == "current" and snapshot["sequence"] > 1
    assert snapshot["presence"] == "off" and snapshot["listeners"]["board"] == "listening"
    capsys.readouterr()
    code = monitor_cli(["--home", "test=" + rt.home, "--json"])
    alerts = json.loads(capsys.readouterr().out)["alerts"]
    assert (code, bool(alerts)) == (int(expected), expected), (snapshot["wake"], alerts)
    if expected:
        assert any("wake" in reason for reason in alerts)
    return snapshot


@pytest.mark.parametrize("target", ["ollama", "claude"])
def test_serve_after_expiry_warns_and_keeps_listening(server, capsys, target):
    rt, monitor, start = server
    worker = start({"target": target, "expires_at": time.time() + 600})
    assert read(rt, monitor, capsys, False)["wake"] == {"active": 0, "uncertain": 0}
    worker.config["expires_at"] = time.time() - 1
    worker.changed.set()
    worker.thread.join(3)
    assert not worker.thread.is_alive() and rt.poke_listener.is_alive()
    before = worker.queue.rows()
    read(rt, monitor, capsys, True)
    assert worker.queue.rows() == before and not rt.stop.is_set()


def test_serve_startup_failure_does_not_look_like_disabled(server, capsys, monkeypatch):
    rt, monitor, start = server

    def fail(rt):
        raise OSError("local failure")

    monkeypatch.setattr(wake, "start_configured", fail)
    assert start({"target": "ollama"}) is None
    assert not (Path(rt.home) / wake.DATABASE).exists()
    read(rt, monitor, capsys, True)
    assert not (Path(rt.home) / wake.DATABASE).exists()


def test_worker_exception_leaves_inbox_owner_and_monitor_up(server, capsys, monkeypatch):
    rt, monitor, start = server

    def broken(self):
        raise RuntimeError("not for the snapshot")

    monkeypatch.setattr(wake.WakeService, "step", broken)
    worker = start({"target": "ollama"})
    worker.thread.join(3)
    assert not worker.thread.is_alive()
    assert rt.poke_listener.is_alive()
    read(rt, monitor, capsys, True)
    assert b"not for the snapshot" not in (Path(rt.home) / status.FILE).read_bytes()


def test_plain_listener_with_old_queue_never_needs_worker(server, capsys):
    rt, monitor, start = server
    wake.WakeQueue(rt._path(wake.DATABASE), namespace=rt.keys.hash)
    assert start(None) is None
    assert read(rt, monitor, capsys, False)["wake"] == {"active": 0, "uncertain": 0}


def wait_for(check):
    end = time.monotonic() + 4
    while not check():
        assert time.monotonic() < end, "worker did not make progress"
        time.sleep(0.01)


def test_expired_webhook_warns_and_reconciles_without_resubmitting(tmp_path, hook, capsys, server):
    rt, monitor, start = server
    _, template = grok(tmp_path, hook.url)
    service = start(template.config)
    enqueue(service.queue, "one")
    service.changed.set()
    wait_for(lambda: hook.requests and service.queue.rows()[0]["dispatch_phase"] == "submitted")
    service.config["expires_at"] = time.time() - 1
    enqueue(service.queue, "two")
    claim = routine(service).claim(json.loads(hook.requests[0]["body"]))
    routine(service).finish(claim["wake_id"], claim["claim_token"], state="completed", result={})
    service.changed.set()
    wait_for(lambda: sorted(row["state"] for row in service.queue.rows()) == ["completed", "pending"])
    assert service.thread.is_alive() and len(hook.requests) == 1
    read(rt, monitor, capsys, True)
    assert len(hook.requests) == 1


def test_preserve_uncertain_and_transport_counts_after_expiry(server, capsys):
    rt, monitor, start = server
    worker = start({"target": "ollama", "expires_at": time.time() - 1})
    worker.thread.join(3)
    enqueue(worker.queue, "queued")
    request = worker.queue.claim_webhook("grok")
    worker.queue.submit_uncertain(request, "test-only")
    monitor.sent("lan", "confirmed", 16, 3)
    row = read(rt, monitor, capsys, True)
    assert row["version"] == 2 and row["sends"]["lan"]["confirmed"] == 1
    assert row["wake"] == {"active": 0, "uncertain": 1}


def test_serve_without_wake_never_creates_queue(server, capsys):
    rt, monitor, start = server
    assert start(None) is None
    assert read(rt, monitor, capsys, False)["wake"] is None
    assert not (Path(rt.home) / wake.DATABASE).exists()


def test_no_false_green_while_a_stream_is_waiting_for_its_next_line(server, capsys, monkeypatch):
    from aamio import wake_cli
    from types import SimpleNamespace
    rt, monitor, _ = server
    rt._save_json(wake.CONFIG, {"enabled": True, "target": "ollama", "expires_at": time.time() + 600})
    observed = []

    def simulated_read(stop):
        rt.pokes.running = rt.pokes.board_ready = True
        worker = rt._wake_service
        worker.config["expires_at"] = time.time() - 1
        worker.changed.set()
        worker.thread.join(3)
        observed.append((stop.wait(1), status.observe(rt)["wake"]))

    monkeypatch.setattr(rt.pokes, "run", simulated_read)
    assert wake_cli.run(SimpleNamespace(wake_command="run"), rt, lambda _: None) == 0
    assert observed == [(True, "error")]
    assert "expired" in capsys.readouterr().out


def test_failed_thread_start_detaches_worker_and_releases_home(tmp_path, monkeypatch):
    home = str(tmp_path / "failed")
    first = Runtime(home=home, host="https://fake.test", archive=False)
    first._save_json(wake.CONFIG, {"enabled": True, "target": "ollama"})
    original = threading.Thread.start

    def fail_one(thread):
        if thread.name == "aamio-wake":
            raise RuntimeError("worker thread could not start")
        return original(thread)

    monkeypatch.setattr(threading.Thread, "start", fail_one)
    monkeypatch.setattr(first.pokes, "_stream_once", lambda stop, on_poke: ("stopped",))
    try:
        first._start_pokes()
        first.close()
        assert first.home_released and "_wake_service" not in first.__dict__
        second = Runtime(home=home, host="https://fake.test", archive=False)
        second.release()
    finally:
        if not first.home_released:
            # Keep the deliberately broken reference from holding the test directory.
            first.__dict__.pop("_wake_service", None)
            first.release()


def test_start_failure_preserves_a_known_uncertain_round(server, capsys, monkeypatch):
    rt, monitor, start = server
    queue = wake.WakeQueue(rt._path(wake.DATABASE), namespace=rt.keys.hash)
    enqueue(queue, "uncertain")
    request = queue.claim_webhook("grok")
    queue.submit_uncertain(request, "test-only")

    def fail(rt):
        raise OSError("state not readable")

    monkeypatch.setattr(wake, "start_configured", fail)
    assert start({"target": "ollama"}) is None
    snap = read(rt, monitor, capsys, True)
    assert snap["wake"] == {"active": 0, "uncertain": 1}
    assert queue.rows()[0]["state"] == "uncertain"

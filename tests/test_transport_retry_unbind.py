"""Run with python -m pytest -q regression_unbind.py using the core under test.

This is a host regression, independent of either template. A one-second
restart can fall between two binding checks. Count actual child starts,
including a child that starts and is removed again on the very next pump.
"""

from contextlib import closing
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import pytest

from aamio import transports
from aamio.runtime import Runtime


CHILD = """
import json, os, sys
with open("starts", "a", encoding="ascii") as file:
    print(os.getpid(), file=file)
assert json.loads(sys.stdin.readline())["t"] == "hello"
print(json.dumps({
    "t": "describe", "aamio_addon": 3, "name": "example", "version": "1",
    "medium": "example", "properties": {
        "max_frame_up": 1200, "max_frame_down": 1200, "rate_up": 1000000, "rate_down": 1000000,
        "direction": "duplex", "addressing": "device", "link_ack": False,
        "metadata_visible_to": "local", "medium_encrypts": False,
    },
}))
print(json.dumps({"t": "status", "state": "down", "reason": "medium unavailable"}))
assert json.loads(sys.stdin.readline())["t"] == "stop"
"""


@pytest.fixture
def paused(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(transports, "time", SimpleNamespace(monotonic=lambda: clock.now, time=time.time, sleep=time.sleep))
    folder = tmp_path / "transport"
    folder.mkdir()
    monkeypatch.setattr(transports, "working_folder", lambda *args: str(folder))
    monkeypatch.setattr(transports, "process_command", lambda name: [sys.executable, "-I", "-B", "-u", "-c", CHILD])
    manifest = SimpleNamespace(medium="example", start_module="example", __version__="1", environment=[])
    with closing(Runtime(home=str(tmp_path / "a"), host="http://127.0.0.1:9")) as owner, \
            closing(Runtime(home=str(tmp_path / "b"), host="http://127.0.0.1:9")) as peer:
        owner.partner_add("peer", peer.keys.public)
        service = owner.transport_service()
        service.manifests = lambda: {"example": manifest}
        transports.bind(owner, "peer", "example")
        service.start(background=False)
        entry = service.running["example"]
        proc = entry["process"]
        assert proc is not None, service.status()
        deadline = time.monotonic() + 5
        while proc.down_since is None:
            assert time.monotonic() < deadline, service.status()
            service.pump(timeout=0.05)
        reported = proc.down_since
        proc.clock = lambda: reported + clock.now
        clock.now = 59.75  # The regular binding refresh still sees peer.
        service.pump(timeout=0)
        assert entry["process"] is proc
        clock.now = 60
        service.pump(timeout=0)
        assert entry["process"] is None and proc.process.poll() == 0
        assert entry["next"] == 61
        yield service, entry, clock, folder / "starts"


@pytest.mark.parametrize("resume", ["pump", "start"])
@pytest.mark.parametrize("unbind", [True, False], ids=["unbound", "still-bound"])
def test_retry_checks_current_bindings(paused, resume, unbind):
    service, entry, clock, starts = paused
    if unbind:
        assert transports.unbind(service.runtime, "peer", "example")["routes"] == []
    clock.now = 61
    if resume == "start":
        service.start(background=False)
    else:
        service.pump(timeout=0)
    launches = starts.read_text(encoding="ascii").splitlines()
    if unbind:
        assert len(launches) == 1, "an unbound transport restarted at the first retry"
        assert entry["process"] is None
    else:
        assert len(launches) == 2 and entry["process"] is not None, service.status()


def test_unreadable_bindings_postpone_retry_until_checked_again(paused):
    service, entry, clock, starts = paused
    bindings = Path(service.config.dir) / "bindings.json"
    original = bindings.read_bytes()
    crashes = list(entry["crashes"])
    try:
        bindings.write_bytes(b"{")
        clock.now = 61
        service.pump(timeout=0)
        assert len(starts.read_text(encoding="ascii").splitlines()) == 1, "started without readable bindings"
        assert entry["process"] is None and entry["down"] is None
        assert entry["next"] == 61 + transports.KNOWN_REFRESH
    finally:
        bindings.write_bytes(original)

    clock.now = 61 + transports.KNOWN_REFRESH - 0.25
    service.pump(timeout=0)
    assert entry["process"] is None
    clock.now += 0.25
    service.pump(timeout=0)
    assert len(starts.read_text(encoding="ascii").splitlines()) == 2
    assert entry["process"] is not None and entry["process"].process.poll() is None
    assert entry["crashes"] == crashes and entry["down"] is None

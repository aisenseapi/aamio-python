"""The integration test starts a real local broker and two unicast LAN processes."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import paho.mqtt.publish as publish
import pytest

from aamio import addons, transports
from aamio.runtime import Runtime
from aamio_mqtt import sensor as s


NAME = "tank1"
CHANNEL = s.topic(NAME)
NOWHERE = "http://127.0.0.1:9"


def value(**changes):
    return dict({"seq": 1, "measured_at": int(time.time()), "level_pct": 42}, **changes)


def encode(**changes):
    return json.dumps(value(**changes)).encode()


@dataclass
class Message:
    payload: bytes
    topic: str = CHANNEL
    retain: bool = False


@pytest.mark.parametrize("bad", [
    Message(b"{" + b"x" * 300), Message(b"[]"), Message(b"\xff"),
    Message(b'{"level_pct":1,"level_pct":2,"seq":3,"measured_at":1000}'),
    Message(encode(measured_at=1000), retain=True), Message(encode(measured_at=1000), "other"),
    *(Message(encode(measured_at=1000, **change)) for change in (
        {"level_pct": -1}, {"level_pct": 101}, {"level_pct": True}, {"level_pct": 1.5},
        {"seq": 0}, {"seq": 2**63}, {"command": "run"})),
    Message(encode(measured_at=699)), Message(encode(measured_at=1001))])
def test_rejects_non_measurements(bad):
    assert s.parse(NAME, bad, 1000) is None


def test_boundaries():
    assert s.parse(NAME, Message(encode(measured_at=700, level_pct=0)), 1000)["level_pct"] == 0
    assert s.parse(NAME, Message(encode(measured_at=1000, level_pct=100)), 1000)["level_pct"] == 100
    for bad in ("#", "a/+", "", "sensor\n", "a" * 33):
        with pytest.raises(ValueError):
            s.topic(bad)


@pytest.fixture
def pair(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AAMIO_ADDONS", "aamio_lan")
    monkeypatch.setenv("AAMIO_HOME", str(tmp_path / "isolated"))
    monkeypatch.setattr(addons, "_home", None)
    monkeypatch.setattr(addons, "_cache", {})
    a = Runtime(home=str(tmp_path / "a"), host=NOWHERE, archive=False)
    b = Runtime(home=str(tmp_path / "b"), host=NOWHERE, archive=False)
    try:
        a.partner_add("b", b.keys.public)
        b.partner_add("a", a.keys.public)
        transports.bind(a, "b", "lan")
        transports.bind(b, "a", "lan")
        yield a, b
    finally:
        if not a.closed:
            a.close()
        b.close()


def test_destination_and_profile(pair, monkeypatch):
    a, b = pair
    for key in [a.keys.public, "bad"]:
        with pytest.raises(ValueError):
            s.check_route(a, "b", key)
    service = a.transport_service()
    monkeypatch.setattr(service, "profile_for", lambda pk: {"mode": "readable"})
    with pytest.raises(ValueError):
        s.check_route(a, "b", b.keys.public)
    monkeypatch.setattr(service.config, "routes", lambda key: [])
    with pytest.raises(ValueError):
        s.check_route(a, "b", b.keys.public)


def test_ambiguous_send_is_never_repeated_on_restart(pair, monkeypatch):
    a, b = pair
    sent = []

    def lost(key, data, *, local_send_until):
        assert local_send_until == data["valid_until"]
        sent.append(data)
        raise ConnectionError()

    monkeypatch.setattr(a, "send", lost)
    with closing(s.ledger(Path(a.home))) as db:
        assert s.forward(a, db, NAME, "b", b.keys.public, value())["status"] == "unknown"
    with closing(s.ledger(Path(a.home))) as db:
        assert s.forward(a, db, NAME, "b", b.keys.public, value())["status"] == "ignored"
        assert s.forward(a, db, NAME, "b", b.keys.public, value(seq=2, measured_at=10))["status"] == "stale"
        with pytest.raises(ValueError):
            s.previous(db, NAME, a.keys.public)
    assert len(sent) == 1


def free_ports(kind):
    with socket.socket(type=kind) as first, socket.socket(type=kind) as second:
        for sock in [first, second]:
            sock.bind(("127.0.0.1", 0))
        return first.getsockname()[1], second.getsockname()[1]


def test_broker_down():
    with pytest.raises(OSError):
        s.listen(NAME, free_ports(socket.SOCK_STREAM)[0], 2, 0)


BROKER = """
import asyncio, sys
from amqtt.broker import Broker

async def run():
    broker = Broker({
        'listeners': {'default': {'type': 'tcp', 'bind': '127.0.0.1:' + sys.argv[1]}},
        'plugins': {'amqtt.plugins.authentication.AnonymousAuthPlugin': {'allow_anonymous': True}}
    })
    await broker.start()
    print('ready', flush=True)
    await asyncio.to_thread(sys.stdin.readline)
    await broker.shutdown()

asyncio.run(run())
"""


def line(stream):
    seen = []
    t = threading.Thread(target=lambda: seen.append(stream.readline()), daemon=True)
    t.start()
    t.join(12)
    assert seen, "listener failed to become ready in time"
    return seen[0].strip()


@contextmanager
def broker(port):
    python = os.getenv("AA_TEST_BROKER_PY")
    if not python:
        pytest.skip("set AA_TEST_BROKER_PY to a Python interpreter with amqtt 0.11.4")
    proc = subprocess.Popen([python, "-I", "-B", "-c", BROKER, str(port)], text=True,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert line(proc.stdout) == "ready"
        yield
    finally:
        proc.stdin.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        proc.stdout.close()


def lan(port, other):
    return dict(os.environ, AAMIO_LAN_PORT=str(port), AAMIO_LAN_BIND="127.0.0.1",
                AAMIO_LAN_BROADCAST="none", AAMIO_LAN_PEERS=f"127.0.0.1:{other}")


def test_real_broker_and_sealed_lan_restart(pair):
    a, b = pair
    port, _ = free_ports(socket.SOCK_STREAM)
    one, two = free_ports(socket.SOCK_DGRAM)
    b.transport_service().environ = lan(two, one)
    b.start(require_inbox=False)
    sender = a.keys.public
    a.close()

    def start(seq, timeout=6):
        cmd = [sys.executable, "-B", "-m", "aamio_mqtt.sensor", "--home", a.home, "--to", "b",
               "--expect-key=" + b.keys.public, "--sensor", NAME, "--port", str(port), "--seconds", str(timeout)]
        process = subprocess.Popen(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=lan(one, two))
        try:
            ready = line(process.stderr)
            if ready != "listening":
                raise AssertionError((ready, process.communicate(timeout=4)))
            for n in seq:
                publish.single(CHANNEL, encode(seq=n), hostname="127.0.0.1", port=port, qos=1)
            out, err = process.communicate(timeout=25)
            assert process.returncode in (0, 2), err
            return json.loads(out)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

    with broker(port):
        publish.single(CHANNEL, encode(seq=99), retain=True, hostname="127.0.0.1", port=port, qos=1)
        assert start([1]) == {"status": "confirmed", "seq": 1}
        received = b.read(wait=5)
        assert len(received) == 1
        msg = received[0]
        assert msg["from_key"] == sender and msg["verified"] and msg["encrypted"] and msg["known_contact"]
        data = msg["body"]["data"]
        assert (data["source"], data["level_pct"], data["sensor"], data["seq"]) == ("local-broker", 42, NAME, 1)
        assert start([1], 2)["status"] == "no_fresh_sample"
        assert not b.read(wait=0)
    with broker(port):
        assert start([1, 2]) == {"status": "confirmed", "seq": 2}
        assert [m["body"]["data"]["seq"] for m in b.read(wait=5)] == [2]
        b.close()
        assert start([3]) == {"status": "not_sent", "seq": 3, "error": "carry_not_sent"}
        state = s.read_status(Path(a.home), NAME, b.keys.public, True)
        assert state["last_seq"] == 2 and state["status"] == "confirmed"
        assert state["history"][0]["status"] == "not_sent"
        restored = Runtime(home=str(b.home), host=NOWHERE, archive=False)
        try:
            restored.transport_service().environ = lan(two, one)
            restored.start(require_inbox=False)
            assert start([3]) == {"status": "confirmed", "seq": 3}
            assert [m["body"]["data"]["seq"] for m in restored.read(wait=5)] == [3]
        finally:
            restored.close()


def test_status_without_identity_or_network(tmp_path):
    args = SimpleNamespace(status=True, sensor=NAME, home=tmp_path, expect_key="target")
    assert s.run(args)["status"] == "empty"
    assert not list(tmp_path.iterdir())
    with closing(s.ledger(tmp_path)) as db:
        with db:
            db.execute("INSERT INTO levels VALUES (?, ?, 5, 'unknown')", (NAME, "target"))
    assert s.run(args) == {"last_seq": 5, "status": "unknown"}
    assert [p.name for p in tmp_path.iterdir()] == ["mqtt-level.sqlite3"]


def test_one_local_peer_and_no_conflicting_hint(pair, monkeypatch):
    a, b = pair
    key = b.keys.public
    monkeypatch.setenv("AAMIO_LAN_BROADCAST", "none")
    for bad in ("0.0.0.0:1234", "10.0.0.255:12", "192.0.2.1:80", "10.0.0.1:0", "10.0.0.1:1,10.0.0.2:2"):
        monkeypatch.setenv("AAMIO_LAN_PEERS", bad)
        with pytest.raises(ValueError):
            s.peer_address(a, key)
    monkeypatch.setenv("AAMIO_LAN_PEERS", "127.0.0.1:1000")
    assert s.peer_address(a, key) == "lan:127.0.0.1:1000"
    monkeypatch.setattr(a.transport_service(), "contact_routes", lambda: {key: "lan:127.0.0.1:2000"})
    with pytest.raises(ValueError):
        s.peer_address(a, key)


def test_restart_rejects_higher_seq_from_an_earlier_observation(pair, monkeypatch):
    a, b = pair
    key = b.keys.public
    sent = []
    now = int(time.time())

    def accept(key, data, *, local_send_until):
        assert local_send_until == data["valid_until"]
        sent.append(data["seq"])
        return {"via": "lan", "status": "confirmed"}

    monkeypatch.setattr(a, "send", accept)
    with closing(s.ledger(Path(a.home))) as db:
        assert s.forward(a, db, NAME, "b", key, value(seq=5, measured_at=now))["status"] == "confirmed"
    with closing(s.ledger(Path(a.home))) as db:
        assert s.measured_since(db, NAME) == now
        assert s.forward(a, db, NAME, "b", key, value(seq=50, measured_at=now-1))["status"] == "stale"
        assert s.previous(db, NAME, key) == (5, "confirmed")
        assert s.forward(a, db, NAME, "b", key, value(seq=6, measured_at=now))["status"] == "confirmed"
    assert sent == [5, 6]


def test_previous_pilot_ledger_and_crash_after_reservation(tmp_path, monkeypatch):
    import sqlite3
    with closing(sqlite3.connect(tmp_path / "mqtt-level.sqlite3")) as db, db:
        db.execute("CREATE TABLE levels (sensor TEXT PRIMARY KEY, partner TEXT, seq INTEGER, outcome TEXT)")
        db.execute("INSERT INTO levels VALUES (?, 'key', 4, 'confirmed')", (NAME,))
    monkeypatch.setattr(s, "check_route", lambda *args: None)
    now = int(time.time())

    def crash(*args, **kwargs):
        raise SystemExit(8)

    rt = SimpleNamespace(send=crash)
    with closing(s.ledger(tmp_path)) as db:
        assert s.previous(db, NAME, "key") == (4, "confirmed")
        assert s.measured_since(db, NAME) == 0
        with pytest.raises(SystemExit):
            s.forward(rt, db, NAME, "b", "key", value(seq=5, measured_at=now))
    with closing(s.ledger(tmp_path)) as db:
        assert s.previous(db, NAME, "key") == (5, "unknown")
        assert s.measured_since(db, NAME) == now
        assert s.forward(rt, db, NAME, "b", "key", value(seq=5))["status"] == "ignored"
        assert s.forward(rt, db, NAME, "b", "key", value(seq=6, measured_at=now-1))["status"] == "stale"


def test_explicit_broker_refusal_does_not_retry(monkeypatch):
    class Refusal:
        def connect(self, *args, **kwargs):
            self.on_connect(self, None, None, SimpleNamespace(is_failure=True), None)

        def disconnect(self):
            pass

    monkeypatch.setattr(s.mqtt, "Client", lambda *a, **k: Refusal())
    monkeypatch.setattr(s.time, "sleep", lambda _: pytest.fail("retry after refusal"))
    with pytest.raises(s.BrokerRefused):
        s.listen(NAME, 1883, 10, 0)


def test_real_subscription_survives_restart_of_broker_in_place(pair):
    a, b = pair
    port, _ = free_ports(socket.SOCK_STREAM)
    one, two = free_ports(socket.SOCK_DGRAM)
    b.transport_service().environ = lan(two, one)
    b.start(require_inbox=False)
    now = int(time.time())
    with closing(s.ledger(Path(a.home))) as db, db:
        db.execute("INSERT INTO levels VALUES (?, ?, 8, 'unknown')", (NAME, b.keys.public))
        db.execute("INSERT INTO measured VALUES (?, ?)", (NAME, now))
    a.close()
    if not os.getenv("AA_TEST_BROKER_PY"):
        pytest.skip("set AA_TEST_BROKER_PY to a Python interpreter with amqtt 0.11.4")
    cmd = [sys.executable, "-B", "-m", "aamio_mqtt.sensor", "--home", a.home, "--to", "b",
           "--expect-key=" + b.keys.public, "--sensor", NAME, "--port", str(port), "--seconds", "35"]
    with subprocess.Popen(cmd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=lan(one, two)) as proc:
        try:
            assert line(proc.stderr) == "reconnecting"  # still starting up
            with broker(port):
                while (ready := line(proc.stderr)) == "reconnecting":
                    pass
                assert ready == "listening"
                publish.single(CHANNEL, encode(seq=8), hostname="127.0.0.1", port=port, qos=1)
            assert line(proc.stderr) == "reconnecting"
            with broker(port):
                while (ready := line(proc.stderr)) == "reconnecting":
                    pass
                assert ready == "listening"
                for seq, timestamp in [(8, now), (50, now-1), (9, now)]:
                    publish.single(CHANNEL, encode(seq=seq, measured_at=timestamp), hostname="127.0.0.1", port=port, qos=1)
                out, err = proc.communicate(timeout=25)
                assert proc.returncode == 0, err
                assert json.loads(out) == {"status": "confirmed", "seq": 9}
            assert [m["body"]["data"]["seq"] for m in b.read(wait=5)] == [9]
            assert s.read_status(Path(a.home), NAME, b.keys.public) == {"status": "confirmed", "last_seq": 9}
        finally:
            if proc.poll() is None:
                proc.kill()

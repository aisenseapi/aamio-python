"""Real host and real carry codec. Only the GATT peripheral is simulated."""
import asyncio
import base64
import json
import os
import sys
import time
from types import SimpleNamespace

import pytest

from aamio import carry, __version__ as core_version
from aamio.crypto import Keys
from aamio.transport_host import TransportProcess
from aamio_ble import transport as ble, __version__


DEVICE = "00:11:22:33:44:55"


def test_host_probe_without_adapter(tmp_path):
    proc = TransportProcess("ble", __version__, [sys.executable, "-u", "-m", "aamio_ble.transport"],
                            str(tmp_path), dict(os.environ, AAMIO_BLE_DEVICE="invalid", AAMIO_BLE_MAX_FRAME="20"))
    try:
        props = proc.start(core_version, "python", str(tmp_path), probe=True)
        assert props["max_frame_up"] == 20 and not props["link_ack"] and not props["medium_encrypts"]
    finally:
        proc.stop()


def test_probe_stays_available_until_host_stops_it(tmp_path):
    proc = TransportProcess("ble", __version__, [sys.executable, "-u", "-m", "aamio_ble.transport"],
                            str(tmp_path), dict(os.environ, AAMIO_BLE_DEVICE="invalid"))
    try:
        proc.start(core_version, "python", str(tmp_path), probe=True)
        assert proc.poll(timeout=0.6) == []
        assert proc.process.poll() is None
    finally:
        proc.stop()
    assert proc.process.poll() is not None


def test_settings():
    assert ble.settings({"AAMIO_BLE_DEVICE": DEVICE}) == (DEVICE, 240)
    for env in ({}, {"AAMIO_BLE_DEVICE": "*"}, {"AAMIO_BLE_DEVICE": DEVICE, "AAMIO_BLE_MAX_FRAME": "513"}):
        with pytest.raises(ValueError):
            ble.settings(env)


def frame(raw):
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def send(ident, payload=b"AF\x00abcd\x00\x01!"):
    return {"t": "send", "to": None, "id": ident, "frame": frame(payload)}


class Peripheral:
    def __init__(self, disconnected, mtu=243, valid=True):
        self.is_connected = True
        self.mtu_size = mtu
        self.disconnected = disconnected
        self.services = self
        self.valid = valid
        self.writes = []
        self.gate = asyncio.Event()
        self.gate.set()

    def get_service(self, uuid):
        assert uuid == ble.SERVICE
        return self if self.valid else None

    def get_characteristic(self, uuid):
        return SimpleNamespace(properties=[{ble.WRITE: "write", ble.INDICATE: "indicate"}[uuid]])

    async def start_notify(self, uuid, callback):
        assert uuid == ble.INDICATE
        self.notify = callback

    async def connect(self):
        pass

    async def disconnect(self):
        self.disconnected(self)

    async def write_gatt_char(self, uuid, value, response):
        assert uuid == ble.WRITE and response
        self.writes.append(value)
        await self.gate.wait()


async def until(fn):
    async def spin():
        while not fn():
            await asyncio.sleep(0.001)
    await asyncio.wait_for(spin(), 3)


async def exercise(test, **kwargs):
    events = []

    async def factory(device, disconnected):
        assert device == DEVICE
        return Peripheral(disconnected, **kwargs)

    central = ble.Central(DEVICE, 240, events.append, factory)
    q = asyncio.Queue()
    serving = asyncio.create_task(central.serve(q))
    try:
        await until(lambda: events)
        await test(central, events)
    finally:
        await q.put({"t": "stop"})
        await asyncio.wait_for(serving, 2)
        assert central.client is None


def test_frames_and_indications():
    async def check(c, events):
        a, b = Keys(os.urandom(32)), Keys(os.urandom(32))
        content = os.urandom(512)
        wire = carry.write(a, b.public_raw, carry.SEALED, carry.MESSAGE, 0, os.urandom(8),
                           1, int(time.time()) + 120, content)
        frames = carry.split(wire, 240)
        for i, part in enumerate(frames):
            c.command(send(str(i), part))
            await c.task
        assert c.client.writes == frames
        host = TransportProcess("ble", __version__, [], ".", {})
        host.frames = {str(i): {"status": "waiting"} for i in range(len(frames))}
        for event in events:
            if event["t"] in ("sent", "link_ack", "error"):
                host._answer(event)
        assert all(f["status"] == "sent" and not f.get("link_ack") for f in host.frames.values())
        assert not any(e["t"] == "link_ack" for e in events)
        for part in frames[::-1]:
            c.client.notify(None, bytearray(part))
        for bad in (b"bad", b"AF\x00abcd\x00\x00!", frames[0] + b"!"):
            c.client.notify(None, bad)
            c.command(send("bad", bad))
        received = [ble.decode(e["frame"], 240) for e in events if e["t"] == "received"]
        assert received == frames[::-1]
        assert len([e for e in events if e.get("code") == "bad_frame"]) == 3
        assert carry.read(carry.reassemble(received), b, [a.public_raw]).content == content
    asyncio.run(exercise(check))


@pytest.mark.parametrize("case", ["disconnected", "cancelled", "write_failed"])
def test_disconnect_cancels_credit_and_blocks_late_results(monkeypatch, case):
    monkeypatch.setattr(ble, "RETRY", 0.01)
    monkeypatch.setattr(ble, "WRITE_TIMEOUT", 0.05 if case == "write_failed" else 8)

    async def check(c, events):
        old = c.client
        old.gate.clear()
        c.command(send("a"))
        await until(lambda: old.writes)
        c.command(send("overlap"))
        if case == "cancelled":
            c.command({"t": "cancel", "id": "a"})
        if case == "disconnected":
            old.disconnected(old)
            old.gate.set()
        await until(lambda: c.client is not None and c.client is not old)
        assert [e["code"] for e in events if e["t"] == "error"] == ["busy"]
        assert not any(e.get("id") == "a" for e in events)
        assert any(e.get("reason") == "unconfirmed write: " + case for e in events)
        host = TransportProcess("ble", __version__, [], ".", {}, clock=lambda: 2)
        host.frames["a"] = {"status": "waiting", "deadline": 1, "line": None}
        host._write = lambda cmd: None
        host.check_time()
        assert host.status("a") == "unknown"
        assert any(e.get("credit") == 0 and e["sends_read"] == 2 for e in events)
        c.command(send("b"))
        old.notify(None, b"AF\x00abcd\x00\x01!")
        old.disconnected(old)
        await c.task
        assert not any(e["t"] == "link_ack" for e in events)
        assert [e["id"] for e in events if e["t"] == "sent"] == ["b"]
        assert not any(e["t"] == "received" for e in events)
        assert events[-1] == {"t": "ready", "credit": 1, "sends_read": 3}
    asyncio.run(exercise(check))


def test_cancel_before_io():
    async def check(c, events):
        client = c.client
        c.command(send("cancel"))
        c.command({"t": "cancel", "id": "cancel"})
        await asyncio.sleep(0)
        assert not client.writes
        assert [e["code"] for e in events if e.get("id") == "cancel"] == ["cancelled"]
    asyncio.run(exercise(check))


@pytest.mark.parametrize("config", [{"mtu": 242}, {"valid": False}])
def test_incompatible_peripheral(config):
    async def check(c, events):
        assert events[0]["state"] == "down"
        c.command(send("bad"))
        assert events[-2]["code"] == "down"
        assert events[-1]["credit"] == 0
    asyncio.run(exercise(check, **config))


def test_real_host_round_trip_over_process_pipes(tmp_path):
    # Only replace the peripheral; launch the actual adapter using the host's line protocol.
    child = """
import importlib.util, sys
from aamio_ble import transport as t
spec = importlib.util.spec_from_file_location("fixture", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
class Echo(m.Peripheral):
    async def write_gatt_char(self, uuid, value, response):
        await super().write_gatt_char(uuid, value, response)
        self.notify(None, value)
async def factory(address, disconnected):
    return Echo(disconnected)
central = t.Central
t.Central = lambda d, n, emit: central(d, n, emit, factory)
t.main()
"""
    env = dict(os.environ, AAMIO_BLE_DEVICE=DEVICE, AAMIO_BLE_MAX_FRAME="240")
    host = TransportProcess("ble", __version__, [sys.executable, "-u", "-c", child, os.path.abspath(__file__)],
                            str(tmp_path), env)
    try:
        host.start(core_version, "python", str(tmp_path))
        end = time.monotonic() + 10
        while not host.room() and time.monotonic() < end:
            host.poll(0.1)
        assert host.room() == 1
        part = b"AF\x00abcd\x00\x01!"
        ident = host.send(part)
        assert ident and not host.room()
        events = []
        while not host.room() and time.monotonic() < end:
            events.extend(host.poll(0.1))
        assert ("received", None, part) in events and ("answer", ident) in events
        assert host.status(ident) == "sent" and not host.frames[ident].get("link_ack")
        assert host.room() == 1
    finally:
        host.stop()


def test_offline_equipment_check_never_accesses_bluetooth(monkeypatch, capsys):
    from aamio_ble import check
    monkeypatch.setattr(ble, "find", lambda *args: pytest.fail("radio use"))
    monkeypatch.setenv("AAMIO_BLE_DEVICE", DEVICE)
    monkeypatch.setenv("AAMIO_BLE_MAX_FRAME", "20")
    assert check.main([]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == "configured" and result["required_mtu"] == 23
    assert DEVICE not in str(result)
    monkeypatch.delenv("AAMIO_BLE_DEVICE")
    assert check.main(["--connect"]) == 2
    assert json.loads(capsys.readouterr().out)["state"] == "configuration_error"


@pytest.mark.parametrize(("mtu", "valid", "state"), [
    (243, True, "compatible"), (23, True, "incompatible"),
    (None, True, "incompatible"), (243, False, "incompatible")])
def test_check_reports_limits_without_subscription_or_writes(monkeypatch, capsys, mtu, valid, state):
    from aamio_ble import check
    clients = []
    closed = []

    async def factory(device, disconnected):
        assert device == DEVICE
        p = Peripheral(closed.append, mtu, valid)
        p.is_connected = True
        clients.append(p)
        return p

    monkeypatch.setattr(ble, "find", factory)
    monkeypatch.setenv("AAMIO_BLE_DEVICE", DEVICE)
    monkeypatch.setenv("AAMIO_BLE_MAX_FRAME", "240")
    assert check.main(["--connect"]) == (0 if state == "compatible" else 2)
    result = json.loads(capsys.readouterr().out)
    assert result["state"] == state and DEVICE not in str(result)
    if mtu == 23:
        assert result["available_frame"] == 20 and "20 bytes" in result["reason"]
    assert clients == closed and not clients[0].writes and not hasattr(clients[0], "notify")


def test_expired_queued_send_and_changed_mtu_before_io():
    async def check(c, events):
        client = c.client
        c.command(dict(send("expired"), deadline_ms=50, _read_at=time.monotonic() - 2))
        await c.task
        assert [e["code"] for e in events if e.get("id") == "expired"] == ["expired"]
        client.mtu_size = 23
        c.command(send("small"))
        await c.task
        assert [e["code"] for e in events if e.get("id") == "small"] == ["mtu_changed"]
        assert not client.writes and c.client is None
        assert [e["credit"] for e in events if e["t"] == "ready"][-1] == 0

    asyncio.run(exercise(check))


def test_mtu_changed_after_write_never_produces_a_receipt():
    async def check(c, events):
        client = c.client
        client.gate.clear()
        c.command(send("inflight"))
        await until(lambda: client.writes)
        client.mtu_size = 23
        client.gate.set()
        await c.task
        assert not any(e.get("id") == "inflight" for e in events)
        assert c.client is None
        assert [e["credit"] for e in events if e["t"] == "ready"][-1] == 0

    asyncio.run(exercise(check))


def test_late_write_after_reconnect_and_old_indication_from_same_device(monkeypatch):
    monkeypatch.setattr(ble, "RETRY", 0.01)

    async def check(c, events):
        client = c.client
        entered = asyncio.Event()
        late = asyncio.Event()

        async def stubborn(*args, **kwargs):
            entered.set()
            try:
                await late.wait()
            except asyncio.CancelledError:
                await late.wait()

        client.write_gatt_char = stubborn
        c.command(dict(send("old"), deadline_ms=70))
        old_write = c.task
        await until(entered.is_set)
        await until(lambda: c.client is not None and c.client is not client)
        assert not old_write.done()
        c.client.gate.clear()
        c.command(send("new"))
        await until(lambda: c.client.writes)
        client.notify(None, b"AF\x00abcd\x00\x01x")
        late.set()
        await old_write
        assert not any(e.get("id") or e["t"] == "received" for e in events)
        c.client.gate.set()
        await c.task
        assert not any(e["t"] == "link_ack" for e in events)
        assert [e["id"] for e in events if e["t"] == "sent"] == ["new"]

    asyncio.run(exercise(check))


def test_reconnect_rechecks_mtu_and_rejects_callback_from_reused_client(monkeypatch):
    monkeypatch.setattr(ble, "RETRY", 0.01)

    async def run():
        events = []
        client = Peripheral(None)
        sizes = iter([243, 23, 243])

        async def factory(_, disconnected):
            client.disconnected = disconnected
            client.mtu_size = next(sizes)
            return client

        c = ble.Central(DEVICE, 240, events.append, factory)
        commands = asyncio.Queue()
        worker = asyncio.create_task(c.serve(commands))
        try:
            await until(lambda: c.client)
            old_callback = client.notify
            client.disconnected(client)
            await until(lambda: c.client and client.notify is not old_callback)
            assert [e["credit"] for e in events if e["t"] == "ready"] == [1, 0, 1]
            assert any("20 bytes" in e.get("reason", "") for e in events)
            old_callback(None, b"AF\x00abcd\x00\x01x")
            client.notify(None, b"AF\x00abcd\x00\x01y")
            assert [ble.decode(e["frame"], 240)[-1:] for e in events if e["t"] == "received"] == [b"y"]
        finally:
            await commands.put({"t": "stop"})
            await asyncio.wait_for(worker, 2)

    asyncio.run(run())


def test_manifest_only_advertises_windows(monkeypatch):
    import importlib.resources
    manifest = json.loads(importlib.resources.files("aamio_ble").joinpath("aamio-addon.json").read_bytes())
    assert manifest["transport"]["platforms"] == ["win32"]
    assert manifest["version"] == __version__
    monkeypatch.setattr(ble.sys, "platform", "linux")
    with pytest.raises(OSError, match="unsupported_platform"):
        asyncio.run(ble.find(DEVICE, None))


def test_late_driver_error_cannot_revoke_reused_client_before_next_send(monkeypatch):
    monkeypatch.setattr(ble, "RETRY", 0.01)

    async def run():
        events = []
        client = Peripheral(None)
        started = asyncio.Event()
        late = asyncio.Event()

        async def factory(_, disconnected):
            client.disconnected = disconnected
            return client

        async def stubborn(*args, **kwargs):
            started.set()
            try:
                await late.wait()
            except asyncio.CancelledError:
                await late.wait()
                raise OSError("old driver completion")

        client.write_gatt_char = stubborn
        central = ble.Central(DEVICE, 240, events.append, factory)
        queue = asyncio.Queue()
        serving = asyncio.create_task(central.serve(queue))
        try:
            await until(lambda: central.client)
            old = client.notify
            central.command(send("old"))
            pending = central.task
            await asyncio.wait_for(started.wait(), 2)
            client.disconnected(client)
            await until(lambda: central.client is client and client.notify is not old)
            # No new send yet. The old task and client still compare equal.
            before = list(events)
            late.set()
            await asyncio.wait_for(pending, 2)
            assert central.client is client and events == before
            assert events[-1] == {"t": "ready", "credit": 1, "sends_read": 1}
            assert not any(e.get("id") == "old" for e in events)
            del client.write_gatt_char
            central.command(send("new"))
            await central.task
            assert [e["id"] for e in events if e["t"] == "sent"] == ["new"]
        finally:
            late.set()
            await queue.put({"t": "stop"})
            await asyncio.wait_for(serving, 2)

    asyncio.run(run())


@pytest.mark.parametrize("case", ["success", "failure", "lost", "overflow", "mtu", "lost_check"])
def test_early_indications_belong_only_to_a_completed_subscription(monkeypatch, case):
    original = ble.available_frame

    def capacity(client):
        if case == "lost_check" and hasattr(client, "notify"):
            client.disconnected(client)
        return original(client)

    monkeypatch.setattr(ble, "available_frame", capacity)
    async def start(self, uuid, callback):
        assert uuid == ble.INDICATE
        self.notify = callback
        frame = bytearray(b"AF\x00abcd\x00\x01x")
        callback(None, frame)
        frame[-1] = ord("y")
        callback(None, frame)
        if case == "failure":
            raise OSError("subscription refused")
        if case == "lost":
            self.disconnected(self)
        if case == "overflow":
            for _ in range(ble.EARLY_FRAMES):
                callback(None, frame)
        if case == "mtu":
            self.mtu_size = 23

    async def check(c, events):
        frames = [ble.decode(e["frame"], 240) for e in events if e["t"] == "received"]
        if case == "success":
            assert [f[-1:] for f in frames] == [b"x", b"y"]
            assert [e["t"] for e in events] == ["status", "ready", "received", "received"]
            c.client.notify(None, b"AF\x00abcd\x00\x01z")
            assert ble.decode(events[-1]["frame"], 240)[-1:] == b"z"
        else:
            assert not frames and c.client is None
            assert not any(e.get("credit") or e.get("state") == "up" for e in events)
            assert any(e.get("state") == "down" for e in events)

    monkeypatch.setattr(Peripheral, "start_notify", start)
    asyncio.run(exercise(check))


@pytest.mark.parametrize(("mtu", "limit"), [(23, 20), (243, 240), (517, 512)])
def test_adv_profile_and_lost_usb_frame(monkeypatch, mtu, limit):
    # Values from AdvBleModem.ino. The BLE response can precede a USB queue drop.
    service = "a5a10000-5e3c-4f1b-9c7d-61616d696f00"
    properties = {"a5a10001-5e3c-4f1b-9c7d-61616d696f00": ["read", "indicate"],
                  "a5a10002-5e3c-4f1b-9c7d-61616d696f00": ["write", "write-without-response"]}
    assert ble.SERVICE == service and "indicate" in properties[ble.INDICATE]
    assert "write" in properties[ble.WRITE]
    monkeypatch.setattr(Peripheral, "get_characteristic",
                        lambda self, uuid: SimpleNamespace(properties=properties[uuid]))

    async def run():
        a, b = Keys(os.urandom(32)), Keys(os.urandom(32))
        content = b"A" * 600
        wire = carry.write(a, b.public_raw, carry.SEALED, carry.MESSAGE, 0, os.urandom(8),
                           1, int(time.time()) + 120, content)
        frames = carry.split(wire, limit)
        events = []
        central = ble.Central(DEVICE, limit, events.append)
        central.lost = asyncio.Event()
        client = central.client = Peripheral(lambda _: None, mtu)
        assert ble.incompatibility(client, limit) is None
        assert ble.available_frame(client) == limit and len(frames[0]) == limit
        for n, frame in enumerate(frames):
            central.command(send(str(n), frame))
            await central.task
        assert client.writes == frames
        assert sum(e["t"] == "sent" for e in events) == len(frames)
        assert not any(e["t"] == "link_ack" for e in events)
        # The peripheral dropped the last frame before the USB peer saw it.
        with pytest.raises(carry.CarryRefused) as exc:
            carry.reassemble(client.writes[:-1])
        assert exc.value.code == "frame_incomplete"
        # Indications in reverse order, with one identical duplicate.
        for frame in frames[::-1] + frames[:1]:
            central.notify(client, central.lost, frame)
        incoming = [ble.decode(e["frame"], limit) for e in events if e["t"] == "received"]
        assert carry.read(carry.reassemble(incoming), b, [a.public_raw]).content == content

    asyncio.run(run())


def test_oversized_frame_is_reported_once_without_receipt_or_data():
    async def check(c, events):
        frame = b"AF\x00abcd\x00\x01" + b"x" * 235
        for _ in range(3):
            c.client.notify(None, frame)
        diag = [e for e in events if e["t"] == "error"]
        assert len(diag) == 1 and "id" not in diag[0]
        assert diag[0]["code"] == "frame_too_large"
        assert "244" in diag[0]["message"] and "240" in diag[0]["message"]
        assert DEVICE not in str(diag) and "xxxx" not in str(diag)
        assert not any(e["t"] in ("received", "link_ack", "sent") for e in events)
        c.client.notify(None, frame[:240])
        assert events[-1]["t"] == "received"

    asyncio.run(exercise(check, mtu=517))


@pytest.mark.parametrize("where", ["idle", "writing", "before", "notify"])
def test_no_credit_or_success_on_a_disconnected_client_with_cached_mtu(monkeypatch, where):
    monkeypatch.setattr(ble, "HEALTH_INTERVAL", .01 if where == "idle" else 1)

    async def check(c, events):
        client = c.client
        if where == "writing":
            client.gate.clear()
            c.command(send("a"))
            await until(lambda: client.writes)
        client.is_connected = False
        if where == "notify":
            client.notify(None, b"AF\x00abcd\x00\x01!")
        if where == "before":
            c.command(send("a"))
        if where == "writing":
            client.gate.set()
        await until(lambda: c.client is None)
        assert not any(e["t"] in ("sent", "received", "link_ack") for e in events)
        assert [e["credit"] for e in events if e["t"] == "ready"] == [1, 0]
        if where == "before":
            assert not client.writes and [e["code"] for e in events if e.get("id") == "a"] == ["disconnected"]
        if where == "writing":
            assert not any(e.get("id") == "a" for e in events)

    asyncio.run(exercise(check))


def test_ambiguous_notification_subscription_is_refused(monkeypatch):
    def mixed(self, uuid):
        return SimpleNamespace(properties=["write"] if uuid == ble.WRITE else ["indicate", "notify"])

    async def check(c, events):
        assert events[0]["state"] == "down"
        assert "without notify" in events[0]["reason"]
        assert c.client is None

    monkeypatch.setattr(Peripheral, "get_characteristic", mixed)
    asyncio.run(exercise(check))

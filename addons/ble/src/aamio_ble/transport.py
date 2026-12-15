"""Aamio contract 3 central for AdvBleModem. Each GATT value holds exactly one AF frame."""
import asyncio
import base64
import binascii
import json
import os
import re
import sys
import threading
import time

from . import __version__

SERVICE = "a5a10000-5e3c-4f1b-9c7d-61616d696f00"
INDICATE = "a5a10001-5e3c-4f1b-9c7d-61616d696f00"
WRITE = "a5a10002-5e3c-4f1b-9c7d-61616d696f00"
ADDRESS = re.compile(r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}")
WRITE_TIMEOUT = 8
RETRY = 3
HEALTH_INTERVAL = 1
EARLY_FRAMES = 8


def settings(env):
    device = env.get("AAMIO_BLE_DEVICE", "")
    if not ADDRESS.fullmatch(device):
        raise ValueError("AAMIO_BLE_DEVICE must name one device as XX:XX:XX:XX:XX:XX")
    return device, frame_limit(env)


def frame_limit(env):
    raw = env.get("AAMIO_BLE_MAX_FRAME", "240")
    if not re.fullmatch(r"[1-9][0-9]{1,2}", raw) or not 20 <= int(raw) <= 512:
        raise ValueError("AAMIO_BLE_MAX_FRAME must be 20 to 512, the same at both ends")
    return int(raw)


def describe(limit):
    return {"t": "describe", "aamio_addon": 3, "name": "ble", "medium": "ble", "version": __version__,
            "properties": {"max_frame_up": limit, "max_frame_down": limit, "rate_up": 5000, "rate_down": 5000,
                           "direction": "half", "addressing": "none", "link_ack": False, "airtime": None,
                           "metadata_visible_to": "range", "medium_encrypts": False}}


def valid(frame, limit):
    return (10 <= len(frame) <= limit and frame.startswith(b"AF\x00")
            and frame[7] < frame[8])


def decode(value, limit):
    if not isinstance(value, str) or len(value) > 684 or not re.fullmatch(r"[\w-]+", value, re.ASCII):
        raise ValueError("frame")
    frame = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if not valid(frame, limit):
        raise ValueError("frame")
    return frame


async def find(device, disconnected):
    # Probe and import alone must never start a scan or access an adapter.
    if sys.platform != "win32":
        raise OSError("unsupported_platform")
    from bleak import BleakClient, BleakScanner
    peripheral = await BleakScanner.find_device_by_address(device, timeout=6.0)
    if peripheral is None:
        raise ConnectionError("device absent")
    return BleakClient(peripheral, disconnected_callback=disconnected, timeout=8.0)


def available_frame(client):
    try:
        mtu = client.mtu_size
    except Exception:
        return 0
    return min(512, mtu - 3) if type(mtu) is int and mtu >= 23 else 0


def connected(client):
    try:
        return bool(client.is_connected)
    except Exception:
        return False


def incompatibility(client, limit):
    service = client.services.get_service(SERVICE)
    rx = service and service.get_characteristic(INDICATE)
    tx = service and service.get_characteristic(WRITE)
    if not rx or "indicate" not in rx.properties or not tx or "write" not in tx.properties:
        return "ADV service needs indications and write with response"
    if "notify" in rx.properties:
        return "ADV requires an indication characteristic without notify"
    return mtu_issue(available_frame(client), limit)


def mtu_issue(available, limit):
    if not available:
        return "MTU unknown or below 23. Check the adapter and reconnect"
    if available < limit:
        return f"MTU too small. Configure at most {available} bytes on both ends and restart"
    return None


class Central:
    def __init__(self, device, limit, emit, factory=find):
        self.device, self.limit, self.emit, self.factory = device, limit, emit, factory
        self.client = self.active = self.task = None
        self.sends_read = 0
        self.io_started = False
        self.last_status = None
        self.stopped = False
        self.warned_limit = False

    def status(self, state, reason):
        if self.last_status != (state, reason):
            self.emit({"t": "status", "state": state, "reason": reason})
            self.last_status = (state, reason)

    def ready(self):
        if not self.stopped:
            self.emit({"t": "ready", "credit": int(self.client is not None and self.active is None),
                       "sends_read": self.sends_read})

    def usable(self, client):
        # A lost connection may still have a cached, plausible MTU.
        if not connected(client):
            self.revoke(client, "disconnected")
            return False
        if available_frame(client) < self.limit:
            self.revoke(client, "mtu_changed")
            return False
        # Reading a driver property can itself dispatch a disconnect.
        return self.client is client and not self.stopped and not self.lost.is_set()

    def notify(self, client, event, data):
        if self.client is not client or self.stopped or self.lost is not event or event.is_set():
            return
        if not self.usable(client) or not valid(data, 512):
            return
        if len(data) > self.limit:
            if not self.warned_limit:
                self.warned_limit = True
                # No id: a diagnostic, never the outcome of an outgoing frame.
                self.emit({"t": "error", "code": "frame_too_large",
                           "message": f"Received {len(data)} bytes, limit {self.limit}. "
                                      "Set the same frame limit on both ends."})
            return
        self.emit({"t": "received", "from": None,
                   "frame": base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")})

    async def subscribe(self, client, event):
        # The BLE stack may deliver indications before start_notify returns.
        # Keep a private, bounded buffer until this subscription is known good.
        early = []

        def receive(_, data):
            if self.stopped or self.lost is not event or event.is_set():
                return
            if self.client is client:
                self.notify(client, event, data)
            elif valid(data, 512):
                if len(early) >= EARLY_FRAMES:
                    event.set()
                    self.status("down", "Too many indications during subscription")
                    return
                early.append(bytes(data))

        await asyncio.wait_for(client.start_notify(INDICATE, receive), 5)
        return early

    def disconnected(self, client, event):
        # Invalidate a pending write synchronously, before a queued completion runs.
        event.set()
        if event is self.lost:
            self.revoke(client, "disconnected")

    def finish(self, code=None):
        if self.active is None:
            return
        ident, self.active = self.active, None
        if code:
            self.emit({"t": "error", "id": ident, "code": code, "message": "BLE frame " + code})
        else:
            self.emit({"t": "sent", "id": ident})
            # An ATT write response alone says nothing about the remote carry endpoint.
        self.ready()

    def revoke(self, client, code):
        if client is None or self.client is not client:
            return
        self.client = None
        if code == "mtu_changed":
            self.status("down", "MTU changed. Check the frame setting at both ends")
        if self.task is not None and self.task is not asyncio.current_task():
            self.task.cancel()
        if self.active is not None and self.io_started:
            # B3.2: error means definitely not sent. A lost write response
            # cannot say that. Leave this id unanswered for the host deadline.
            self.active = None
            self.status("down", "unconfirmed write: " + code)
            self.ready()
        elif self.active is not None:
            self.finish(code)
        else:
            self.ready()
        self.lost.set()

    async def write(self, client, event, frame, deadline):
        current = asyncio.current_task()

        def owns():
            return (not self.stopped and self.task is current and self.client is client
                    and self.lost is event and not event.is_set())

        if not owns():
            return
        if time.monotonic() >= deadline:
            return self.finish("expired")
        if not self.usable(client):
            return

        def expire():
            if owns():
                self.revoke(client, "write_failed")

        # Release the failed connection even if the BLE backend ignores a
        # cancellation. A late driver task cannot settle the next write.
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return self.finish("expired")
        timer = asyncio.get_running_loop().call_later(remaining, expire)
        try:
            # A synchronous connection or MTU check may outlast the budget.
            if not owns():
                return
            if time.monotonic() >= deadline:
                return self.finish("expired")
            self.io_started = True
            await client.write_gatt_char(WRITE, frame, response=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            if owns():
                self.revoke(client, "write_failed")
        else:
            # A driver can suppress cancellation or return after a stall in
            # the event loop. Neither case proves an on-time acknowledgement.
            if not owns():
                return
            if time.monotonic() >= deadline:
                return self.revoke(client, "late_write")
            if not self.usable(client) or not owns():
                return
            if time.monotonic() >= deadline:
                return self.revoke(client, "late_write")
            self.finish()
        finally:
            timer.cancel()

    def command(self, msg):
        if msg["t"] == "cancel":
            if self.active is not None and msg["id"] == self.active:
                self.revoke(self.client, "cancelled")
            return
        if msg["t"] != "send":
            return
        self.sends_read += 1
        if self.active is not None:
            self.emit({"t": "error", "id": msg["id"], "code": "busy", "message": "BLE write pending"})
            self.ready()
            return
        self.active = msg["id"]
        self.io_started = False
        if self.client is None:
            return self.finish("down")
        if msg.get("to") is not None:
            return self.finish("bad_address")
        try:
            frame = decode(msg.get("frame"), self.limit)
        except (ValueError, binascii.Error):
            return self.finish("bad_frame")
        ms = msg.get("deadline_ms", 30000)
        if type(ms) is not int or not 0 < ms < 2**63:
            return self.finish("bad_deadline")
        deadline = msg.get("_read_at", time.monotonic()) + min(ms / 1000, WRITE_TIMEOUT)
        self.task = asyncio.create_task(self.write(self.client, self.lost, frame, deadline))

    async def maintain(self):
        while not self.stopped:
            client = None
            lost = self.lost = asyncio.Event()
            reason = "device unavailable or incompatible"
            try:
                client = await self.factory(self.device, lambda source, event=lost: self.disconnected(source, event))
                await asyncio.wait_for(client.connect(), 10)
                issue = incompatibility(client, self.limit)
                if issue:
                    reason = issue
                    raise ConnectionError(reason)
                early = await self.subscribe(client, lost)
                if not self.stopped and not lost.is_set() and connected(client):
                    if available_frame(client) < self.limit:
                        reason = "MTU changed during subscription. Check the frame setting at both ends"
                        raise ConnectionError(reason)
                    if lost.is_set():
                        reason = "Disconnected during subscription"
                        raise ConnectionError(reason)
                    self.client = client
                    self.warned_limit = False
                    self.status("up", "connected to ADV modem")
                    self.ready()
                    for data in early:
                        self.notify(client, lost, data)
                    early.clear()
                    while not lost.is_set():
                        try:
                            await asyncio.wait_for(lost.wait(), HEALTH_INTERVAL)
                        except asyncio.TimeoutError:
                            self.usable(client)
                reason = "disconnected"
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reason += " (" + type(exc).__name__ + ")"
            finally:
                if client is not None:
                    self.revoke(client, "disconnected")
                    try:
                        await asyncio.wait_for(client.disconnect(), 2)
                    except Exception:
                        pass
            if not self.stopped:
                if reason != "disconnected" or not self.last_status or self.last_status[0] != "down":
                    self.status("down", reason)
                await asyncio.sleep(RETRY)

    async def serve(self, commands):
        connection = asyncio.create_task(self.maintain())
        try:
            while True:
                msg = await commands.get()
                if msg["t"] == "stop":
                    break
                self.command(msg)
        finally:
            self.stopped = True
            connection.cancel()
            await asyncio.gather(connection, return_exceptions=True)
            if self.task:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)


def emit(message):
    print(json.dumps(message, separators=(",", ":")), flush=True)


def read_commands(loop, q):
    # Keep the blocking Windows pipe off Bleak's event loop. Bound outstanding commands.
    def put(value):
        asyncio.run_coroutine_threadsafe(q.put(value), loop).result()

    try:
        for line in sys.stdin:
            msg = json.loads(line)
            if not isinstance(msg, dict) or "t" not in msg:
                break
            msg["_read_at"] = time.monotonic()
            put(msg)
            if msg["t"] == "stop":
                return
    except (ValueError, KeyError):
        pass
    put({"t": "stop"})


async def run(central):
    commands = asyncio.Queue(maxsize=8)
    threading.Thread(target=read_commands, args=(asyncio.get_running_loop(), commands), daemon=True).start()
    await central.serve(commands)


def main():
    hello = json.loads(sys.stdin.readline())
    if hello.get("t") != "hello":
        raise SystemExit("expected hello")
    try:
        if hello.get("probe"):
            emit(describe(frame_limit(os.environ)))
            # The host drains queued events together. An immediate EOF can
            # overtake its processing of describe and look like a failed start.
            # Stay idle until stop or EOF, without creating a BLE client.
            for line in sys.stdin:
                if json.loads(line).get("t") == "stop":
                    break
            return
        device, limit = settings(os.environ)
    except ValueError as exc:
        raise SystemExit(str(exc))
    emit(describe(limit))
    asyncio.run(run(Central(device, limit, emit)))


if __name__ == "__main__":
    main()

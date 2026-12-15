"""Advance only the adapter's clock. No sleep, radio, or event loop clock patch."""
import asyncio
import base64
from types import SimpleNamespace

import pytest

from aamio_ble import transport as ble


FRAME = b"AF\x00abcd\x00\x01!"


@pytest.mark.parametrize("phase", ["before", "after"])
@pytest.mark.parametrize("cause", ["deadline", "disconnect"])
def test_driver_read_can_invalidate_write(monkeypatch, phase, cause):
    async def run():
        clock, events, writes = [0.0], [], []
        monkeypatch.setattr(ble, "time", SimpleNamespace(monotonic=lambda: clock[0]))
        central = ble.Central("00:11:22:33:44:55", 240, events.append)
        central.lost = asyncio.Event()

        class Device:
            is_connected = True

            @property
            def mtu_size(self):
                # A synchronous backend property can block or process a callback.
                if bool(writes) == (phase == "after"):
                    if cause == "deadline":
                        clock[0] = 0.05
                    else:
                        central.disconnected(self, central.lost)
                return 243

            async def write_gatt_char(self, uuid, frame, response):
                assert uuid == ble.WRITE and response
                writes.append(frame)

        central.client = Device()
        central.command({"t": "send", "id": "a", "deadline_ms": 50,
                         "frame": base64.urlsafe_b64encode(FRAME).decode().rstrip("=")})
        await central.task
        answers = [e for e in events if e.get("id") == "a"]
        assert not any(e["t"] in ("sent", "link_ack") for e in events)
        if phase == "before":
            assert not writes and len(answers) == 1
            assert answers[0]["code"] == ("expired" if cause == "deadline" else "disconnected")
        else:
            assert writes == [FRAME] and not answers
            assert central.client is None and not events[-1].get("credit")
            assert any(e.get("state") == "down" for e in events)

    asyncio.run(run())

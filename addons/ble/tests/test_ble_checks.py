"""Probe the simulated device and the import path without a radio."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from aamio_ble import check, transport as ble


@pytest.mark.parametrize(("mtu", "available"), [(23, 20), (None, 0)])
def test_device_check_rejects_changed_capacity(monkeypatch, mtu, available):
    class Device:
        is_connected = True
        readings = iter([243, mtu])

        @property
        def mtu_size(self):
            return next(self.readings)

        async def connect(self):
            self.services = self

        def get_service(self, uuid):
            assert uuid == ble.SERVICE
            return self

        def get_characteristic(self, uuid):
            return SimpleNamespace(properties=[{ble.INDICATE: "indicate", ble.WRITE: "write"}[uuid]])

        async def disconnect(self):
            self.is_connected = False

    device = Device()

    async def factory(*args):
        return device

    monkeypatch.setattr(ble, "find", factory)
    result = asyncio.run(check.inspect("00:11:22:33:44:55", 240))
    assert result["state"] == "incompatible" and result["available_frame"] == available
    assert not device.is_connected


@pytest.mark.parametrize("error", [None, ImportError, OSError])
def test_backend_probe_offline_and_redacted(monkeypatch, capsys, error):
    calls = []

    def load():
        calls.append("import")
        if error:
            raise error("private-path-placeholder")

    monkeypatch.delenv("AAMIO_BLE_DEVICE", raising=False)
    monkeypatch.setattr(ble, "find", lambda *args: pytest.fail("must never scan"))
    monkeypatch.setattr(check, "_load_winrt", load)
    monkeypatch.setattr(check, "sys", SimpleNamespace(platform="win32"))
    assert check.main(["--backend"]) == (2 if error else 0)
    result = json.loads(capsys.readouterr().out)
    assert calls == ["import"] and "private-path-placeholder" not in str(result)
    assert result["state"] == ("unavailable" if error else "backend_ready")
    if error:
        assert result["error"] == error.__name__


def test_backend_rejects_other_platforms_or_combined_modes(monkeypatch, capsys):
    monkeypatch.setattr(check, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(check, "_load_winrt", lambda: pytest.fail("must never load"))
    assert check.main(["--backend"]) == 2
    assert json.loads(capsys.readouterr().out)["state"] == "unsupported_platform"
    with pytest.raises(SystemExit) as exc:
        check.main(["--backend", "--connect"])
    assert exc.value.code == 2

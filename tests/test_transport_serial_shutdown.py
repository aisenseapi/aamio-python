"""Serialize the reader, writer and stop paths without opening hardware."""
import importlib.util
import io
from pathlib import Path
import threading

import pytest

PATH = Path(__file__).resolve().parents[1] / "addons/serial/src/aamio_serial/transport.py"
spec = importlib.util.spec_from_file_location("serial_transport_shutdown", PATH)
serial = importlib.util.module_from_spec(spec)
spec.loader.exec_module(serial)


def make_transport(monkeypatch, mode="legacy"):
    modem = serial.Modem()
    env = {"AAMIO_SERIAL_PORT": "loop://"}
    if mode == "direct":
        env["AAMIO_SERIAL_DIRECT"] = "1"
    elif mode == "tagged":
        env["AAMIO_SERIAL_PROTOCOL"] = "tagged"
    modem.settings = serial.Settings(env)
    modem.say = lambda event: None
    monkeypatch.setattr(serial.sys, "stdin", io.StringIO('{"t":"stop"}\n'))
    return modem


class Handle:
    def __init__(self):
        self.closes = 0
        self.closing = threading.Event()
        self.resume = threading.Event()

    def close(self):
        self.closes += 1
        if self.closes == 1:
            self.closing.set()
            assert self.resume.wait(4), "driver cleanup must run outside the modem lock"


def test_stop_wakes_reader_without_recursive_close(monkeypatch):
    modem = make_transport(monkeypatch)
    port = Handle()
    reading = threading.Event()
    monkeypatch.setattr(serial, "open_port", lambda *args: port)

    def read(handle):
        reading.set()
        assert handle.closing.wait(4)
        return "stopped"

    def reader():
        try:
            modem.hear()
        finally:
            port.resume.set()

    modem.read = read
    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    assert reading.wait(4)
    modem.run()
    thread.join(4)
    assert not thread.is_alive() and port.closes == 1
    assert modem.port is modem.opened_at is None


@pytest.mark.parametrize("mode", ["legacy", "tagged", "direct"])
def test_stop_during_blocked_write_only_closes_once(monkeypatch, mode):
    modem = make_transport(monkeypatch, mode)
    port = modem.port = Handle()
    started = threading.Event()
    replies = []

    def write(line):
        started.set()
        assert port.closing.wait(4)
        raise OSError("unplugged")

    def send():
        try:
            replies.append(modem.send("f-1", {"frame": serial.b64url(b"AF" + bytes(20))}))
        finally:
            port.resume.set()

    port.write = write
    modem.given("f-1")
    thread = threading.Thread(target=send, daemon=True)
    thread.start()
    assert started.wait(4)
    modem.run()
    thread.join(4)
    assert not thread.is_alive() and port.closes == 1
    assert modem.port is None and replies[0]["code"] == "send_failed"


def test_old_write_error_cannot_close_reopened_port(monkeypatch):
    modem = make_transport(monkeypatch, "tagged")
    old = modem.port = Handle()
    new = Handle()
    old.resume.set()

    def write(line):
        # The reader has already detached and closed old before this write fails.
        with modem.link:
            modem.port = None
        old.close()
        with modem.link:
            modem.port = new
            modem.opened_at = 123.0
        raise OSError("old handle")

    old.write = write
    modem.given("f-1")
    result = modem.send("f-1", {"frame": serial.b64url(b"AF" + bytes(20))})
    assert result["code"] == "send_failed"
    assert old.closes == 1 and not new.closes
    assert modem.port is new and modem.opened_at == 123.0

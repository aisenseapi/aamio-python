"""Small checks on the process and its medium. test_host.py runs the real core."""

import io
import json
import os
import subprocess
import sys
from importlib.resources import files
from unittest.mock import MagicMock, Mock

import pytest

from aamio_loopdemo import NAME, __version__, transport as tr


def test_probe_matches_the_embedded_manifest_without_a_device():
    manifest = json.loads(files("aamio_loopdemo").joinpath("aamio-addon.json").read_text("utf-8"))
    module = manifest["transport"]["start"]["python"]
    assert manifest["environment"] == ["AAMIO_LOOPDEMO_PORT", "AAMIO_LOOPDEMO_PEER"]
    result = subprocess.run(
        [sys.executable, "-B", "-m", module], timeout=10, check=True, capture_output=True,
        input=b'{"t":"hello","aamio_addon":3,"probe":true}\n{"t":"stop"}\n',
        env=dict(os.environ, AAMIO_LOOPDEMO_PORT="no-device"),
    )
    assert not result.stderr
    description, = result.stdout.splitlines()
    data = json.loads(description)
    assert data["t"] == "describe"
    assert data["aamio_addon"] == manifest["aamio_addon"] == 3
    assert data["name"] == manifest["name"] == NAME
    assert data["medium"] == manifest["transport"]["medium"] == NAME
    assert data["version"] == manifest["version"] == __version__
    assert data["properties"]["link_ack"] is False
    assert data["properties"]["medium_encrypts"] is False


@pytest.mark.parametrize("line", [
    b"[]\n", b"\xff\n", b"{\n", b'{"t":"stop"}', b" " * tr.MAX_LINE + b"{}\n",
    b'{"t":"hello","aamio_addon":2}\n', b'{"t":"hello","aamio_addon":3,"probe":"yes"}\n',
], ids=["array", "not-utf8", "half-object", "no-newline", "too-long", "contract-2", "probe-not-bool"])
# Short ids: pytest puts the id in PYTEST_CURRENT_TEST, and on Windows a variable holds at most 32767 characters.
def test_invalid_control_line_stops_cleanly(monkeypatch, line, capsys):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(line)))
    assert tr.main() == 1
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("port", ["", "0", "1023", "65536", "٤٨١٠١", "host:48101", "48102"])
def test_bad_or_identical_ports(monkeypatch, port):
    monkeypatch.setenv("AAMIO_LOOPDEMO_PORT", port)
    monkeypatch.setenv("AAMIO_LOOPDEMO_PEER", "48102")
    with pytest.raises(ValueError):
        tr.LoopDemo()


@pytest.fixture
def demo(monkeypatch):
    monkeypatch.setenv("AAMIO_LOOPDEMO_PORT", "48101")
    monkeypatch.setenv("AAMIO_LOOPDEMO_PEER", "48102")
    return tr.LoopDemo()


def send(demo, **changes):
    line = dict({"id": "f-1", "frame": "-_8", "to": None, "deadline_ms": 30000}, **changes)
    return demo.send(line, tr.time.monotonic())


@pytest.mark.parametrize(("change", "code"), [
    ({"frame": ""}, "bad_frame"), ({"frame": "A"}, "bad_frame"),
    ({"frame": "+/8"}, "bad_frame"), ({"frame": "-_8="}, "bad_frame"),
    ({"frame": "-_9"}, "bad_frame"), ({"frame": 5}, "bad_frame"),
    ({"frame": tr.encode(bytes(tr.MAX_FRAME + 1))}, "too_large"),
    ({"to": "loopdemo:48103"}, "bad_address"), ({"to": []}, "bad_address"),
    ({"deadline_ms": 0}, "deadline"), ({"deadline_ms": True}, "deadline"),
])
def test_rejection_does_not_write_to_the_socket(demo, change, code):
    demo.sock = Mock()
    answer = send(demo, **change)
    assert (answer["t"], answer["id"], answer["code"]) == ("error", "f-1", code)
    demo.sock.sendto.assert_not_called()


def test_down_failed_and_accepted_are_distinct(demo):
    assert send(demo)["code"] == "down"
    demo.sock = Mock()
    demo.sock.sendto.side_effect = OSError()
    assert send(demo)["code"] == "send_failed"
    demo.sock.sendto.side_effect = None
    assert send(demo) == {"t": "sent", "id": "f-1"}
    demo.sock.sendto.assert_called_with(b"LD1\xfb\xff", ("127.0.0.1", 48102))
    frame = bytes(tr.MAX_FRAME)
    assert send(demo, id="f-2", to=demo.address, frame=tr.encode(frame)) == {"t": "sent", "id": "f-2"}
    demo.sock.sendto.assert_called_with(b"LD1" + frame, demo.peer)


def test_missing_target_and_expired_time_never_send(demo, monkeypatch):
    demo.sock = Mock()
    monkeypatch.setattr(tr, "time", Mock(monotonic=lambda: 10))
    request = {"t": "send", "id": "f-1", "frame": "YQ", "deadline_ms": 1000}
    assert demo.send(request, 10)["code"] == "bad_address"
    assert demo.send(dict(request, to=None), 9)["code"] == "deadline"
    demo.sock.sendto.assert_not_called()


def test_count_follows_the_process_through_a_lost_socket(demo, monkeypatch):
    lines = []
    monkeypatch.setattr(tr, "say", lines.append)
    opened = MagicMock()
    # Receive fails, the first rebind fails too, the next one succeeds.
    monkeypatch.setattr(tr.socket, "socket", Mock(side_effect=[opened, OSError(), opened]))
    monkeypatch.setattr(demo.stopping, "wait", lambda _: None)
    monkeypatch.setattr(demo.stopping, "is_set", Mock(side_effect=[False, False, False, True]))
    monkeypatch.setattr(demo, "listen", Mock(side_effect=[OSError(), None]))
    demo.sends_read = 3
    demo.hear()
    assert [line.get("state", line["t"]) for line in lines] == ["up", "ready", "down", "up", "ready"]
    assert [line["sends_read"] for line in lines if line["t"] == "ready"] == [3, 3]
    assert demo.sock is None


def test_crossed_send_is_counted_and_never_replayed(demo, monkeypatch):
    # A send can cross a down already on its way to the host.
    lines = []
    sock = Mock()
    monkeypatch.setattr(tr, "say", lines.append)
    monkeypatch.setattr(demo, "hear", lambda: None)

    def commands():
        request = {"t": "send", "id": "f-1", "to": None, "frame": "YQ", "deadline_ms": 1000}
        yield request
        demo.sock = sock
        demo.ready()
        yield {"t": "cancel", "id": "f-1"}
        yield dict(request, id="f-2")
        yield {"t": "cancel", "id": "f-2"}
        yield {"t": "stop"}

    monkeypatch.setattr(tr, "read_line", commands().__next__)
    demo.run()
    assert [line["t"] for line in lines] == ["error", "ready", "sent", "ready"]
    assert lines[0]["code"] == "down" and lines[0]["id"] == "f-1"
    assert lines[1]["sends_read"] == 1 and lines[3]["sends_read"] == 2
    assert lines[2]["id"] == "f-2"
    sock.sendto.assert_called_once_with(b"LD1a", demo.peer)


def test_only_frames_from_the_configured_peer_reach_the_core(demo, monkeypatch):
    heard = []
    monkeypatch.setattr(tr, "say", heard.append)
    monkeypatch.setattr(tr.select, "select", lambda *_: ([True], [], []))
    sock = Mock()
    sock.recvfrom.side_effect = [
        ConnectionResetError(), BlockingIOError(),
        (b"LD1x", ("127.0.0.1", 48103)), (b"LD1x", ("127.0.0.2", 48102)),
        (b"bad", demo.peer), (b"LD1", demo.peer), (b"LD1" + bytes(tr.MAX_FRAME + 1), demo.peer),
        (b"LD1\xff", demo.peer), OSError("device lost"),
    ]
    with pytest.raises(OSError, match="device lost"):
        demo.listen(sock)
    assert heard == [{"t": "received", "from": "loopdemo:48102", "frame": "_w"}]

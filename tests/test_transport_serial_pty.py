"""The serial transport (addons/serial) on a real tty: a pty opened through pyserial's own port class.

tests/test_transport_serial.py reaches its modem through a pyserial URL, socket://, which never touches the code a
port of the operating system goes through. Here the port is a pty of Linux or macOS, opened by its name as
/dev/ttyUSB0 is, and the other end of it is this file, as a modem or as a cable. That is the port code of the
operating system and of pyserial, and no hardware: what a physical modem, a cable or a radio module does is not tried
by this.

The transport is spoken to over the lines of contract 3 and not through the core, so the file needs pyserial and
nothing else, and runs without pytest as well:

    python3 tests/test_transport_serial_pty.py
"""

import base64
import json
import os
import pathlib
import queue
import subprocess
import sys
import tempfile
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
SERIAL = ROOT / "addons" / "serial" / "src"
POSIX = os.name == "posix"

try:
    import pytest
except ImportError:  # run as a script where pytest is not installed
    pytest = None

if pytest is not None:
    pytestmark = pytest.mark.skipif(not POSIX, reason="a pty, which Windows does not have")
    pytest.importorskip("serial", reason="pyserial, which the transport opens the port with")

if POSIX:
    import pty
    import tty

FRAME = b"AF" + bytes(20)
OTHER = b"AF" + bytes(range(30))


def b64url(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


class Tty:
    """One pty: the transport opens the slave by its name, and the test holds the master."""

    def __init__(self):
        self.master, self.slave = pty.openpty()
        tty.setraw(self.slave)
        os.set_blocking(self.master, False)
        self.name = os.ttyname(self.slave)
        self.seen = b""

    def write(self, data):
        left = data
        until = time.monotonic() + 20
        while left and time.monotonic() < until:
            try:
                left = left[os.write(self.master, left):]
            except BlockingIOError:
                time.sleep(0.005)
        assert not left, "the pty took no more"

    def line(self, seconds=10):
        """The next line the transport wrote to its port."""
        until = time.monotonic() + seconds
        while b"\n" not in self.seen:
            assert time.monotonic() < until, "no line on the port in %d seconds, only %r" % (seconds, self.seen)
            try:
                self.seen += os.read(self.master, 4096)
            except BlockingIOError:
                time.sleep(0.02)
        line, self.seen = self.seen.split(b"\n", 1)
        return line.decode("ascii", "replace")

    def close(self):
        for fd in (self.master, self.slave):
            try:
                os.close(fd)
            except OSError:
                pass


class Transport:
    """The transport as its own process, with only the variables it is given, spoken to in lines."""

    def __init__(self, **settings):
        env = {key: value for key, value in os.environ.items() if key.upper() in ("PATH", "LANG", "LC_ALL")}
        # The add-on from this tree, and after it what this run was given: pyserial may come from there.
        env["PYTHONPATH"] = os.pathsep.join([str(SERIAL)] + [path for path in os.environ.get("PYTHONPATH", "").split(os.pathsep) if path])
        env.update({"AAMIO_SERIAL_" + key.upper(): str(value) for key, value in settings.items()})
        self.process = subprocess.Popen([sys.executable, "-u", "-m", "aamio_serial.transport"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.PIPE, env=env, text=True, encoding="utf-8")
        self.lines = queue.Queue()
        self.notes = []
        self.sent = 0
        threading.Thread(target=self._out, daemon=True).start()
        threading.Thread(target=self._err, daemon=True).start()

    def _out(self):
        for line in self.process.stdout:
            self.lines.put(json.loads(line))

    def _err(self):
        for line in self.process.stderr:
            self.notes.append(line.rstrip())

    def say(self, message):
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def until(self, wanted, seconds=20):
        """Every line up to and with the first one wanted takes."""
        got = []
        until = time.monotonic() + seconds
        while True:
            assert time.monotonic() < until, "not said in %d seconds: %r, and on standard error %r" % (seconds, got, self.notes[-3:])
            try:
                got.append(self.lines.get(timeout=0.1))
            except queue.Empty:
                continue
            if wanted(got[-1]):
                return got

    def started(self):
        self.say({"t": "hello"})
        return self.until(kind("ready"))

    def send(self, frame):
        self.sent += 1
        self.say({"t": "send", "id": self.sent, "to": None, "frame": b64url(frame)})
        return self.sent

    def answer(self, seconds=20):
        return self.until(lambda message: message.get("t") in ("sent", "error"), seconds)[-1]

    def stop(self):
        """The exit code and how long the stop took."""
        began = time.monotonic()
        try:
            self.say({"t": "stop"})
            self.process.stdin.close()
        except OSError:
            pass
        try:
            return self.process.wait(timeout=10), time.monotonic() - began
        except subprocess.TimeoutExpired:
            self.process.kill()
            return "killed", time.monotonic() - began


def kind(name):
    return lambda message: message.get("t") == name


def test_a_pty_is_opened_as_the_port_and_frames_go_both_ways_through_a_modem():
    port = Tty()
    transport = Transport(port=port.name, answer=3)
    try:
        said = transport.started()
        described = next(message for message in said if message["t"] == "describe")
        status = next(message for message in said if message["t"] == "status")
        assert described["properties"]["max_frame_up"] == 64 and status["state"] == "up" and port.name in status["reason"]

        frame_id = transport.send(FRAME)
        assert port.line() == "TX " + b64url(FRAME)
        port.write(b"TXOK rssi=-40\n")
        assert transport.answer() == {"t": "sent", "id": frame_id}
        transport.until(kind("ready"))

        port.write(("RX %s -72 9.5\n" % b64url(OTHER)).encode("ascii"))
        assert transport.until(kind("received"))[-1]["frame"] == b64url(OTHER)

        # A line that comes in two pieces is one line.
        whole = ("RX %s\n" % b64url(FRAME + b"\x01")).encode("ascii")
        port.write(whole[:20])
        time.sleep(0.3)
        port.write(whole[20:])
        assert transport.until(kind("received"))[-1]["frame"] == b64url(FRAME + b"\x01")

        transport.send(OTHER)
        assert port.line() == "TX " + b64url(OTHER)
        port.write(b"TXERR busy\n")
        refused = transport.answer()
        assert refused["t"] == "error" and refused["code"] == "send_failed" and "TXERR busy" in refused["message"]
        transport.until(kind("ready"))

        # A line of the modem's own that begins as an answer does is talk, and the answer after it is the answer.
        transport.send(FRAME + b"\x03")
        assert port.line() == "TX " + b64url(FRAME + b"\x03")
        port.write(b"TXOKAY heard\nTXERR busy\n")
        refused = transport.answer()
        assert refused["t"] == "error" and refused["code"] == "send_failed" and "TXERR busy" in refused["message"]
        transport.until(kind("ready"))

        # A modem that says nothing in the 3 seconds it has here: not sent, and not said so before they have passed.
        transport.send(FRAME + b"\x02")
        assert port.line() == "TX " + b64url(FRAME + b"\x02")
        began = time.monotonic()
        silent = transport.answer(10)
        assert silent["t"] == "error" and silent["code"] == "send_failed" and 2.5 <= time.monotonic() - began <= 6

        # No frame is given to a modem that owes an answer. As late again, the transport says down and why, and when the
        # answer comes, up and ready. The frame after it is then answered for itself.
        down = transport.until(lambda message: message.get("t") == "status" and message.get("state") == "down", 10)[-1]
        assert "has not answered a frame given" in down["reason"]
        port.write(b"TXOK late\n")
        after = transport.until(kind("ready"), 10)
        assert [message["state"] for message in after if message.get("t") == "status"] == ["up"]
        next_id = transport.send(OTHER + b"\x04")
        assert port.line() == "TX " + b64url(OTHER + b"\x04")
        port.write(b"TXERR busy\n")
        assert transport.answer() == {"t": "error", "id": next_id, "code": "send_failed", "message": "the modem said TXERR busy"}
    finally:
        code, seconds = transport.stop()
        port.close()
    assert code == 0 and seconds < 5


def test_noise_and_a_line_with_no_end_are_let_go_and_the_next_frame_comes_in():
    port = Tty()
    transport = Transport(port=port.name)
    try:
        transport.started()
        port.write(bytes(range(256)) * 4 + b"\n")
        for _ in range(60):
            port.write(b"x" * 4096)
        port.write(b"\n")
        port.write(("RX %s\n" % b64url(OTHER)).encode("ascii"))
        assert transport.until(kind("received"), 30)[-1]["frame"] == b64url(OTHER)
        assert transport.process.poll() is None
    finally:
        code, _ = transport.stop()
        port.close()
    assert code == 0


def test_a_port_that_goes_away_is_said_and_one_of_its_name_that_comes_back_is_opened_again():
    port = Tty()
    transport = Transport(port=port.name, answer=3)
    again = None
    try:
        transport.started()
        name = port.name
        port.close()
        down = transport.until(lambda message: message.get("t") == "status" and message.get("state") == "down", 15)[-1]
        assert "went away" in down["reason"] and name in down["reason"]
        again = Tty()
        if again.name != name:
            # The system gave the new pty another name, so there is no port of that name to come back to.
            if pytest is not None:
                pytest.skip("the new pty is %s and not %s" % (again.name, name))
            return "the new pty is %s and not %s" % (again.name, name)
        said = transport.until(kind("ready"), 20)
        assert "up" in [message.get("state") for message in said if message["t"] == "status"]
        frame_id = transport.send(OTHER)
        assert again.line() == "TX " + b64url(OTHER)
        again.write(b"TXOK\n")
        assert transport.answer() == {"t": "sent", "id": frame_id}
    finally:
        code, seconds = transport.stop()
        for one in (port, again):
            if one is not None:
                one.close()
    assert code == 0 and seconds < 5


def test_an_old_reply_on_a_reopened_tty_cannot_confirm_the_next_frame():
    import select

    with tempfile.TemporaryDirectory() as folder:
        name = pathlib.Path(folder) / "modem"
        first, second = Tty(), Tty()
        name.symlink_to(first.name)
        transport = Transport(port=str(name), answer=1, late=2, link_ack=1)
        stop_rx = threading.Event()
        probe = b"AF" + b"r" * 21

        def announce():
            # pySerial flushes input as it opens the new tty. A received probe proves the new reader is listening.
            while not stop_rx.wait(0.1):
                second.write(("RX " + b64url(probe) + "\n").encode("ascii"))

        announcer = threading.Thread(target=announce, daemon=True)
        try:
            transport.started()
            a = transport.send(FRAME)
            assert first.line() == "TX " + b64url(FRAME)
            outcome = transport.answer()
            assert (outcome["id"], outcome["t"], outcome["code"]) == (a, "error", "send_failed")
            transport.until(lambda m: m.get("state") == "down")

            replacement = name.with_name("new-port")
            replacement.symlink_to(second.name)
            replacement.replace(name)
            first.close()
            first = None
            b = transport.send(OTHER)
            announcer.start()
            seen = transport.until(lambda m: m.get("t") == "received" and m.get("frame") == b64url(probe))
            stop_rx.set()
            assert not any(m.get("credit", 0) > 0 for m in seen)
            assert not select.select([second.master], [], [], 0.15)[0], "B reached the new tty before A's reply"

            second.write(b"TXOK old\n")
            assert second.line() == "TX " + b64url(OTHER)
            second.write(b"TXERR busy\n")
            seen = transport.until(lambda m: m.get("t") == "ready" and m.get("credit") == 1)
            assert [(m["t"], m.get("code")) for m in seen if m.get("id") == b] == [("error", "send_failed")]
        finally:
            stop_rx.set()
            if announcer.ident is not None:
                announcer.join()
            code, _ = transport.stop()
            if first is not None:
                first.close()
            second.close()
        assert code == 0


def test_tagged_answers_on_a_tty_only_settle_the_matching_attempt():
    port = Tty()
    transport = Transport(port=port.name, protocol="tagged", answer=1, link_ack=1)
    try:
        transport.started()
        first = transport.send(FRAME)
        verb, old_id, data = port.line().split()
        assert (verb, data) == ("TXID", b64url(FRAME))
        missing = transport.answer()
        assert (missing["t"], missing["id"], missing["code"]) == ("error", first, "send_failed")
        transport.until(kind("ready"))

        second = transport.send(FRAME)
        verb, current_id, data = port.line().split()
        assert (verb, data) == ("TXID", b64url(FRAME))
        assert old_id != current_id
        port.write(("TXOKID %s\nTXOK untagged\nTXERRID %s busy\n" % (old_id, current_id)).encode("ascii"))
        events = transport.until(kind("ready"))
        results = [m for m in events if m.get("id") == second]
        assert [(m["t"], m.get("code")) for m in results] == [("error", "send_failed")]

        third = transport.send(OTHER)
        verb, third_id, data = port.line().split()
        assert (verb, data) == ("TXID", b64url(OTHER))
        port.write(("TXOKID %s\n" % third_id).encode("ascii"))
        events = transport.until(kind("ready"))
        assert [m["t"] for m in events if m.get("id") == third] == ["sent", "link_ack"]
    finally:
        code, _ = transport.stop()
        port.close()
    assert code == 0


def test_straight_between_two_transports_over_two_ptys_joined_as_a_cable():
    a, b = Tty(), Tty()
    joined = threading.Event()
    joined.set()

    def cable(source, target):
        while joined.is_set():
            try:
                data = os.read(source.master, 4096)
            except BlockingIOError:
                time.sleep(0.005)
                continue
            except OSError:
                return
            if data:
                target.write(data)

    for source, target in ((a, b), (b, a)):
        threading.Thread(target=cable, args=(source, target), daemon=True).start()
    # DTR and RTS are set on one of them: a pty has no such lines, and the port opens all the same.
    one = Transport(port=a.name, direct=1, baud=9600, dtr="on", rts="off")
    two = Transport(port=b.name, direct=1, baud=9600)
    try:
        first, _ = one.started(), two.started()
        described = next(message for message in first if message["t"] == "describe")
        # What 9600 baud carries: 960 bytes a second, seven tenths of them the frame's.
        assert described["properties"]["rate_up"] == 672.0
        frame_id = one.send(FRAME)
        assert two.until(kind("received"))[-1]["frame"] == b64url(FRAME)
        assert one.answer() == {"t": "sent", "id": frame_id}
        largest = b"AF" + bytes(62)
        frame_id = two.send(largest)
        assert one.until(kind("received"))[-1]["frame"] == b64url(largest)
        assert two.answer() == {"t": "sent", "id": frame_id}
    finally:
        joined.clear()
        codes = [one.stop()[0], two.stop()[0]]
        a.close()
        b.close()
    assert codes == [0, 0]


def test_a_port_that_is_not_there_is_said_down_with_its_name_and_stop_still_ends_it():
    transport = Transport(port="/dev/ttyNOSUCH", answer=3)
    try:
        transport.say({"t": "hello"})
        down = transport.until(kind("status"), 10)[-1]
        assert down["state"] == "down" and "does not open" in down["reason"] and "/dev/ttyNOSUCH" in down["reason"]
    finally:
        code, seconds = transport.stop()
    assert code == 0 and seconds < 5


if __name__ == "__main__":
    if not POSIX:
        raise SystemExit("not run: a pty is of Linux and macOS")
    failed = 0
    for name, test in sorted(globals().items()):
        if name.startswith("test_") and callable(test):
            try:
                skipped = test()
                print("  skip  %s: %s" % (name, skipped) if skipped else "  ok    " + name)
            except BaseException as error:
                failed += 1
                print("  FAIL  %s: %s: %s" % (name, error.__class__.__name__, str(error)[:300]))
    raise SystemExit(1 if failed else 0)

"""The serial transport (addons/serial) as a transport under contract 3, spoken to as the core speaks to it.

The modem is tests/serial_modem.py, reached through a pyserial URL, so the transport runs as it does with a port: its
own process, started by the core's TransportProcess with only the variables its manifest lists. What a published
transport promises: a probe gets a description without a setting or a port; a setting it cannot start with ends it with
a line that names the variable; a frame is sent when the modem says TXOK and not when it says TXERR or nothing; what
the modem hears comes in only when it is a frame; a frame cancelled before it was given to the modem is not sent; and a
modem that goes away is said, and gets room again when it is back.
"""

import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import threading
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SERIAL = ROOT / "addons" / "serial" / "src"
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from aamio import transport_host
from aamio.transport_host import TransportProcess
from serial_modem import Modem, b64url

pytest.importorskip("serial", reason="pyserial, which the transport reaches the modem with")

MANIFEST = json.loads((SERIAL / "aamio_serial" / "aamio-addon.json").read_text(encoding="utf-8"))
# Long enough to be a frame, as the core makes them.
FRAME = b"AF" + bytes(20)
OTHER = b"AF" + bytes(range(30))


def transport(folder, log=None, **settings):
    env = transport_host.environment([], base={key: value for key, value in os.environ.items() if key.upper() in ("PATH", "SYSTEMROOT", "TEMP", "TMP")})
    env["PYTHONPATH"] = str(SERIAL)
    env.update({"AAMIO_SERIAL_" + key.upper(): str(value) for key, value in settings.items()})
    folder.mkdir(parents=True, exist_ok=True)
    return TransportProcess("serial", MANIFEST["version"], [sys.executable, "-u", "-m", "aamio_serial.transport"], str(folder), env, log=log)


def with_room(process, seconds=20):
    until = time.monotonic() + seconds
    events = []
    while process.room() <= 0:
        assert time.monotonic() < until, (process.last_error, events)
        events.extend(process.poll(timeout=0.05))
    return events


def sent(process, frame, seconds=20):
    """One frame and its answer, (status, reason), as the core sees it."""
    until = time.monotonic() + seconds
    frame_id = process.send(frame)
    while frame_id is None:
        assert time.monotonic() < until, "no room"
        process.poll(timeout=0.05)
        frame_id = process.send(frame)
    while process.status(frame_id) == "waiting":
        assert time.monotonic() < until, process.last_error
        process.poll(timeout=0.05)
    return process.status(frame_id), process.frames[frame_id].get("reason"), frame_id


def until_event(process, wanted, seconds=20):
    """Poll until an event that wanted takes comes: every event seen on the way."""
    until = time.monotonic() + seconds
    seen = []
    while time.monotonic() < until:
        seen.extend(process.poll(timeout=0.05))
        if any(wanted(event) for event in seen):
            return seen
    raise AssertionError("not seen in %d seconds: %r" % (seconds, seen))


@pytest.fixture
def modem():
    made = []

    def make(**how):
        one = Modem(**how)
        made.append(one)
        return one

    yield make
    for one in made:
        one.close()


def test_the_manifest_names_every_variable_the_transport_reads_and_its_version():
    assert MANIFEST["aamio_addon"] == 3 and MANIFEST["name"] == "serial" and MANIFEST["transport"]["medium"] == "serial"
    assert MANIFEST["transport"]["start"] == {"python": "aamio_serial.transport"}
    assert MANIFEST["transport"]["permissions"] == ["serial", "radio"]
    source = (SERIAL / "aamio_serial" / "transport.py").read_text(encoding="utf-8")
    assert set(re.findall(r'"(AAMIO_SERIAL_[A-Z_]+)"', source)) == set(MANIFEST["environment"])
    package = re.search(r'__version__ = "([^"]+)"', (SERIAL / "aamio_serial" / "__init__.py").read_text(encoding="utf-8")).group(1)
    module = re.search(r'NAME, VERSION = "serial", "([^"]+)"', source).group(1)
    assert MANIFEST["version"] == package == module


def test_a_probe_describes_it_without_a_setting_and_opens_no_port(tmp_path, modem):
    """enable starts the transport without the variables its manifest asks for, to see it describe itself (B3)."""
    bare = transport(tmp_path / "bare")
    try:
        bare.start("0.0.0-test", "python", str(tmp_path / "bare"), probe=True)
        assert bare.medium == "serial"
        assert bare.properties == {"max_frame_up": 64, "max_frame_down": 64, "rate_up": 200.0, "rate_down": 200.0, "direction": "half",
                                   "addressing": "none", "link_ack": False, "airtime": None, "metadata_visible_to": "range",
                                   "medium_encrypts": False}
    finally:
        bare.stop()
    # Given a port all the same, a probe leaves it alone and gives no room.
    there = modem()
    given = transport(tmp_path / "given", port=there.url)
    try:
        given.start("0.0.0-test", "python", str(tmp_path / "given"), probe=True)
        time.sleep(1.0)
        assert given.poll(timeout=0.1) == [] and given.room() == 0
        assert there.connections == 0
    finally:
        given.stop()


@pytest.mark.parametrize("settings, said", [
    ({}, "AAMIO_SERIAL_PORT is the modem's serial port"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_BAUD": "fast"}, "AAMIO_SERIAL_BAUD is the port's speed"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_BAUD": "0"}, "AAMIO_SERIAL_BAUD is the port's speed"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_MAX_FRAME": "9"}, "AAMIO_SERIAL_MAX_FRAME is the largest frame"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_MAX_FRAME": "65536"}, "AAMIO_SERIAL_MAX_FRAME is the largest frame"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_MAX_FRAME": "64.5"}, "AAMIO_SERIAL_MAX_FRAME is the largest frame"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_RATE": "0"}, "AAMIO_SERIAL_RATE is bytes a second"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_RATE": "nan"}, "AAMIO_SERIAL_RATE is bytes a second"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_ANSWER": "0"}, "AAMIO_SERIAL_ANSWER is seconds the modem has"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_ANSWER": "26"}, "AAMIO_SERIAL_ANSWER is seconds the modem has"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_LINK_ACK": "yes"}, "AAMIO_SERIAL_LINK_ACK is 1 when TXOK means"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_DIRECT": "yes"}, "AAMIO_SERIAL_DIRECT is 1 when the port is a line straight to another aamio"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_DIRECT": "1", "AAMIO_SERIAL_LINK_ACK": "1"}, "AAMIO_SERIAL_LINK_ACK is for a modem that answers"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_VISIBLE": "everyone"}, "AAMIO_SERIAL_VISIBLE is who sees that frames go"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_DTR": "1"}, "AAMIO_SERIAL_DTR is on or off"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_RTS": "low"}, "AAMIO_SERIAL_RTS is on or off"),
])
def test_a_setting_it_cannot_start_with_ends_it_with_1_and_says_which(tmp_path, settings, said):
    env = {key: value for key, value in os.environ.items() if not key.startswith("AAMIO_SERIAL_")}
    env.update(settings, PYTHONPATH=str(SERIAL))
    hello = {"t": "hello", "aamio_addon": 3, "aamio": {"version": "0.0.0-test", "runtime": "python"}, "state_dir": str(tmp_path)}
    result = subprocess.run([sys.executable, "-m", "aamio_serial.transport"], input=json.dumps(hello) + "\n", env=env,
                            capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 1 and said in result.stderr, result.stderr
    assert "Traceback" not in result.stderr


def test_it_describes_the_medium_its_settings_say(tmp_path, modem):
    there = modem()
    process = transport(tmp_path / "t", port=there.url, max_frame=255, rate=1200, link_ack=1, visible="local")
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        assert process.properties["max_frame_up"] == 255 and process.properties["max_frame_down"] == 255
        assert process.properties["rate_up"] == 1200.0 and process.properties["link_ack"] is True
        assert process.properties["metadata_visible_to"] == "local" and process.properties["direction"] == "half"
    finally:
        process.stop()


def test_a_frame_goes_to_the_modem_as_one_tx_line_and_is_sent_when_it_says_txok(tmp_path, modem):
    there = modem()
    process = transport(tmp_path / "t", port=there.url)
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        events = with_room(process)
        assert ("status", "up", "a modem on %s" % there.url) in events
        status, reason, frame_id = sent(process, FRAME)
        assert (status, reason) == ("sent", None)
        assert there.taken == [FRAME] and there.lines == ["TX " + b64url(FRAME)]
        assert not process.frames[frame_id].get("link_ack"), "TXOK is not a confirmation from the medium unless the setting says so"
        # One at a time, and room again after each.
        with_room(process)
        assert sent(process, OTHER)[0] == "sent" and there.taken == [FRAME, OTHER]
    finally:
        process.stop()


def test_with_link_ack_set_a_txok_is_also_the_mediums_confirmation(tmp_path, modem):
    there = modem()
    process = transport(tmp_path / "t", port=there.url, link_ack=1)
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        with_room(process)
        status, _reason, frame_id = sent(process, FRAME)
        assert status == "sent"
        until = time.monotonic() + 5
        while not process.frames[frame_id].get("link_ack") and time.monotonic() < until:
            process.poll(timeout=0.05)
        assert process.frames[frame_id].get("link_ack") is True
    finally:
        process.stop()


def test_a_frame_the_modem_refuses_is_not_sent_and_its_words_are_kept(tmp_path, modem):
    there = modem(answers="err")
    process = transport(tmp_path / "t", port=there.url)
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        with_room(process)
        status, reason, _ = sent(process, FRAME)
        assert (status, reason) == ("not_sent", "send_failed")
        assert process.last_error[1] == "send_failed" and "the modem said TXERR channel busy" in process.last_error[2]
        # It goes on: room again, and the next frame is tried.
        with_room(process)
        there.answers = "ok"
        assert sent(process, OTHER)[0] == "sent"
    finally:
        process.stop()


def test_a_modem_that_does_not_answer_in_time_is_a_frame_not_sent_and_says_what_is_not_known(tmp_path, modem):
    there = modem(answers="silent")
    process = transport(tmp_path / "t", port=there.url, answer=1)
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        with_room(process)
        began = time.monotonic()
        status, reason, _ = sent(process, FRAME)
        assert (status, reason) == ("not_sent", "send_failed") and 0.9 <= time.monotonic() - began < 8
        assert "did not answer within 1 seconds: whether the frame went is not known" in process.last_error[2]
        assert there.taken == [FRAME]
        # No room while the modem's answer may still come: as long again, and then it goes on.
        answered = time.monotonic()
        assert process.room() <= 0
        with_room(process)
        assert 0.6 <= time.monotonic() - answered < 6, "room only after the wait for a late answer"
        there.answers = "ok"
        assert sent(process, OTHER)[0] == "sent"
    finally:
        process.stop()


def test_an_answer_that_comes_late_is_never_taken_for_the_next_frame(tmp_path, modem):
    """The lines do not say which TX an answer is for. A TXOK that came after its time was taken as the answer to the
    frame after it, which the modem then refused: sent was said of a frame that never went (found by this test's first
    form, 4 December 2026)."""
    there = modem(answers="hold")
    logged = []
    process = transport(tmp_path / "t", log=logged.append, port=there.url, answer=2)
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        with_room(process)
        assert sent(process, FRAME)[:2] == ("not_sent", "send_failed")
        # Now the modem answers the first frame, late, and refuses whatever comes after.
        there.release.set()
        time.sleep(0.3)
        there.answers = "err"
        with_room(process)
        assert sent(process, OTHER)[:2] == ("not_sent", "send_failed")
        assert "the modem said TXERR channel busy" in process.last_error[2]
        assert there.taken == [FRAME, OTHER]
        until = time.monotonic() + 5
        while not any("answered after the 2 seconds it has: TXOK" in line for line in logged) and time.monotonic() < until:
            time.sleep(0.05)
        assert any("answered after the 2 seconds it has: TXOK" in line for line in logged), logged
    finally:
        process.stop()


def test_a_frame_larger_than_the_medium_takes_never_reaches_the_modem(tmp_path, modem):
    there = modem()
    process = transport(tmp_path / "t", port=there.url, max_frame=32)
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        with_room(process)
        status, reason, _ = sent(process, b"AF" + bytes(40))
        assert (status, reason) == ("not_sent", "too_large") and "AAMIO_SERIAL_MAX_FRAME" in process.last_error[2]
        assert there.taken == []
    finally:
        process.stop()


def test_what_the_modem_hears_comes_in_only_when_it_is_a_frame_and_its_own_talk_goes_to_the_log(tmp_path, modem):
    there = modem()
    logged = []
    process = transport(tmp_path / "t", log=logged.append, port=there.url, max_frame=64)
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        with_room(process)
        assert there.connected()
        there.say("NOW routes 3")                                  # the modem's own talk
        there.say("RX !!!notbase64 -70 9")                         # not base64url
        there.say("RX %s -70 9" % b64url(b"AF" + bytes(3)))        # shorter than a frame
        there.say("RX %s -70 9" % b64url(b"XX" + bytes(20)))       # does not begin with AF
        there.say("RX %s -70 9" % b64url(b"AF" + bytes(80)))       # larger than the medium takes
        there.say("RX")                                            # nothing after it
        there.hear(FRAME)                                          # a frame, with what the modem says of the signal
        there.say("RX " + b64url(OTHER))                           # a frame, and nothing more
        seen = until_event(process, lambda event: event == ("received", None, OTHER))
        assert [event for event in seen if event[0] == "received"] == [("received", None, FRAME), ("received", None, OTHER)]
        # What the transport writes to standard error comes through a thread of the core's own, a moment after the events.
        until = time.monotonic() + 10
        both = lambda: any("NOW routes 3" in line for line in logged) and any("RX line(s) so far did not hold a frame" in line for line in logged)
        while not both() and time.monotonic() < until:
            time.sleep(0.05)
        assert any(line == "transport serial: aamio-serial: modem: NOW routes 3" for line in logged), logged
        assert any("RX line(s) so far did not hold a frame" in line for line in logged), logged
        # Still there, and still sending.
        assert sent(process, FRAME)[0] == "sent"
    finally:
        process.stop()


def test_much_talk_from_the_modem_is_counted_and_not_all_logged(tmp_path, modem):
    there = modem()
    logged = []
    process = transport(tmp_path / "t", log=logged.append, port=there.url)
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        with_room(process)
        assert there.connected()
        for number in range(60):
            there.say("ROUTE %d" % number)
        there.hear(FRAME)
        until_event(process, lambda event: event == ("received", None, FRAME))
        # The frame came after the talk, so all of the talk that is logged was written before it. It comes through a
        # thread of the core's own, a moment after the events: wait for the twenty, and then see that no more come.
        until = time.monotonic() + 10
        while len([line for line in logged if "modem: ROUTE" in line]) < 20 and time.monotonic() < until:
            time.sleep(0.05)
        time.sleep(0.5)
        talk = [line for line in logged if "modem: ROUTE" in line]
        assert len(talk) == 20, len(talk)
    finally:
        process.stop()


def test_a_frame_that_comes_back_with_the_bytes_it_was_sent_with_is_an_echo_and_is_let_go(tmp_path, modem):
    there = modem()
    logged = []
    process = transport(tmp_path / "t", log=logged.append, port=there.url)
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        with_room(process)
        assert sent(process, FRAME)[0] == "sent"
        there.hear(FRAME)   # its own frame, back
        there.hear(OTHER)   # somebody else's
        seen = until_event(process, lambda event: event == ("received", None, OTHER))
        assert [event for event in seen if event[0] == "received"] == [("received", None, OTHER)]
        until = time.monotonic() + 5
        while not any("the line echoes" in line for line in logged) and time.monotonic() < until:
            time.sleep(0.05)
        assert any("the line echoes" in line for line in logged), logged
    finally:
        process.stop()


def test_straight_to_another_aamio_a_frame_is_written_as_an_rx_line_and_sent_when_its_time_has_passed(tmp_path, modem):
    there = modem(answers="silent")   # on a line nobody answers
    process = transport(tmp_path / "t", port=there.url, direct=1, rate=100)
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        events = with_room(process)
        assert ("status", "up", "a line on %s straight to another aamio" % there.url) in events
        began = time.monotonic()
        status, reason, _ = sent(process, FRAME)
        # 22 bytes at 100 a second: the frame is sent when the line has had the time to carry it.
        assert (status, reason) == ("sent", None) and 0.15 <= time.monotonic() - began < 5
        until = time.monotonic() + 5
        while not there.lines and time.monotonic() < until:
            time.sleep(0.05)
        assert there.lines == ["RX " + b64url(FRAME)] and there.taken == [], "the other end reads it as a frame heard"
        # What the other end writes the same way comes in.
        there.say("RX " + b64url(OTHER))
        until_event(process, lambda event: event == ("received", None, OTHER))
        with_room(process)
        assert sent(process, OTHER)[0] == "sent"
    finally:
        process.stop()


def test_straight_the_rate_left_out_is_what_the_ports_own_speed_carries(tmp_path, modem):
    there = modem(answers="silent")
    process = transport(tmp_path / "t", port=there.url, direct=1, baud=9600)
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        # 960 bytes a second on the line, and seven tenths of them are the frame's.
        assert process.properties["rate_up"] == pytest.approx(672.0) and process.properties["rate_down"] == pytest.approx(672.0)
        assert process.properties["link_ack"] is False and process.properties["max_frame_up"] == 64
    finally:
        process.stop()


def test_a_port_that_does_not_open_is_said_once_and_gets_room_when_the_modem_is_there(tmp_path, modem):
    there = modem(listening=False, port=free_port())
    process = transport(tmp_path / "t", port=there.url)
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        seen = until_event(process, lambda event: event[0] == "status")
        downs = [event for event in seen if event[0] == "status"]
        assert downs[0][1] == "down" and "the port %s does not open" % there.url in downs[0][2]
        assert process.room() <= 0
        # It tries again every five seconds, and the tries that fail after the first say nothing more.
        until, more = time.monotonic() + 12, []
        while time.monotonic() < until:
            more.extend(process.poll(timeout=0.2))
        assert [event for event in more if event[0] == "status"] == [], "down is said once"
        there.listen()
        seen = until_event(process, lambda event: event[:2] == ("status", "up"), seconds=30)
        assert [event for event in seen if event[0] == "status"] == [("status", "up", "a modem on %s" % there.url)]
        with_room(process)
        assert sent(process, FRAME)[0] == "sent"
    finally:
        process.stop()


def test_a_modem_that_goes_away_is_said_and_there_is_room_again_when_it_is_back(tmp_path, modem):
    there = modem()
    process = transport(tmp_path / "t", port=there.url)
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        with_room(process)
        assert sent(process, FRAME)[0] == "sent"
        assert there.connected()
        there.go_away()
        seen = until_event(process, lambda event: event[:2] == ("status", "down"))
        assert "the port %s went away" % there.url in next(event for event in seen if event[:2] == ("status", "down"))[2]
        assert process.room() <= 0, "no room from a transport that said down"
        there.listen()
        until_event(process, lambda event: event[:2] == ("status", "up"), seconds=30)
        # Up and then ready: the core takes room only from a ready that comes after up.
        with_room(process)
        assert sent(process, OTHER)[0] == "sent" and there.taken == [FRAME, OTHER]
    finally:
        process.stop()


def test_a_modem_that_goes_away_while_a_frame_waits_for_its_answer_leaves_the_frame_not_sent(tmp_path, modem):
    there = modem(answers="silent")
    process = transport(tmp_path / "t", port=there.url, answer=25)
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        with_room(process)
        frame_id = process.send(FRAME)
        until = time.monotonic() + 10
        while not there.taken and time.monotonic() < until:
            process.poll(timeout=0.05)
        assert there.taken == [FRAME]
        there.go_away()
        until = time.monotonic() + 15
        while process.status(frame_id) == "waiting" and time.monotonic() < until:
            process.poll(timeout=0.05)
        assert process.status(frame_id) == "not_sent" and process.frames[frame_id]["reason"] == "send_failed"
        assert "the port went away before the modem answered" in process.last_error[2]
    finally:
        process.stop()


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Spoken:
    """The transport as its own process, spoken to line by line: for what the core's own host never does."""

    def __init__(self, tmp_path, **settings):
        env = {key: value for key, value in os.environ.items() if not key.startswith("AAMIO_SERIAL_")}
        env.update({"AAMIO_SERIAL_" + key.upper(): str(value) for key, value in settings.items()}, PYTHONPATH=str(SERIAL))
        self.process = subprocess.Popen([sys.executable, "-u", "-m", "aamio_serial.transport"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, env=env, cwd=str(tmp_path))
        self.said = []
        self.lock = threading.Lock()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for raw in self.process.stdout:
            with self.lock:
                self.said.append(json.loads(raw))

    def write(self, message):
        self.process.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
        self.process.stdin.flush()

    def wait_for(self, wanted, seconds=20):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            with self.lock:
                found = [message for message in self.said if wanted(message)]
            if found:
                return found
            time.sleep(0.05)
        with self.lock:
            raise AssertionError("not said in %d seconds: %r" % (seconds, self.said))

    def stop(self):
        """Stopped, also when it has ended already: a pipe to a process that is gone takes nothing and may not close."""
        if self.process.poll() is None:
            try:
                self.write({"t": "stop"})
                self.process.wait(10)
            except (OSError, subprocess.TimeoutExpired):
                self.process.kill()
                self.process.wait()
        for stream in (self.process.stdin, self.process.stdout):
            try:
                stream.close()
            except OSError:
                pass


def test_a_frame_cancelled_before_it_was_given_to_the_modem_is_not_sent(tmp_path, modem):
    """B3.2: a cancel for a frame not yet sent is answered cancelled, and one for a frame already sent is ignored."""
    there = modem(answers="hold")
    spoken = Spoken(tmp_path, port=there.url)
    try:
        spoken.write({"t": "hello", "aamio_addon": 3, "aamio": {"version": "0.0.0-test", "runtime": "python"}, "state_dir": str(tmp_path)})
        spoken.wait_for(lambda message: message.get("t") == "ready")
        spoken.write({"t": "send", "id": "f-1", "to": None, "frame": b64url(FRAME), "deadline_ms": 30000})
        until = time.monotonic() + 10
        while not there.taken and time.monotonic() < until:
            time.sleep(0.05)
        assert there.taken == [FRAME]
        # The second is given while the first waits for its TXOK, and cancelled there; so is the first, too late.
        spoken.write({"t": "send", "id": "f-2", "to": None, "frame": b64url(OTHER), "deadline_ms": 30000})
        spoken.write({"t": "cancel", "id": "f-2"})
        spoken.write({"t": "cancel", "id": "f-1"})
        time.sleep(0.5)
        there.release.set()
        answers = spoken.wait_for(lambda message: message.get("id") == "f-2")
        assert answers[0]["t"] == "error" and answers[0]["code"] == "cancelled"
        first = spoken.wait_for(lambda message: message.get("id") == "f-1")
        assert [message["t"] for message in first] == ["sent"], "a frame already with the modem is sent, whatever is cancelled after"
        assert there.taken == [FRAME], "the cancelled frame never reached the modem"
        # Room is said after each answer, with every send that was read counted.
        readies = spoken.wait_for(lambda message: message.get("t") == "ready" and message.get("sends_read") == 2)
        assert all(message["credit"] == 1 for message in readies)
    finally:
        spoken.stop()


def test_it_stops_at_once_also_while_a_frame_waits_for_the_modem(tmp_path, modem):
    there = modem(answers="silent")
    spoken = Spoken(tmp_path, port=there.url, answer=25)
    try:
        spoken.write({"t": "hello", "aamio_addon": 3, "aamio": {"version": "0.0.0-test", "runtime": "python"}, "state_dir": str(tmp_path)})
        spoken.wait_for(lambda message: message.get("t") == "ready")
        spoken.write({"t": "send", "id": "f-1", "to": None, "frame": b64url(FRAME), "deadline_ms": 30000})
        until = time.monotonic() + 10
        while not there.taken and time.monotonic() < until:
            time.sleep(0.05)
        began = time.monotonic()
        spoken.write({"t": "stop"})
        assert spoken.process.wait(10) == 0 and time.monotonic() - began < 5
    finally:
        spoken.stop()


def test_dtr_and_rts_are_set_before_the_port_opens_only_where_the_settings_say_so():
    sys.path.insert(0, str(SERIAL))
    try:
        from aamio_serial import transport as module
    finally:
        sys.path.remove(str(SERIAL))

    class Port:
        def __init__(self):
            self.steps = []

        def __setattr__(self, name, value):
            if name in ("dtr", "rts"):
                self.steps.append((name, value))
            object.__setattr__(self, name, value)

        def open(self):
            self.steps.append(("open", None))

    class Library:
        def __init__(self):
            self.asked = None
            self.port = Port()

        def serial_for_url(self, url, baud, **how):
            self.asked = (url, baud, how)
            return self.port

    both = Library()
    settings = module.Settings({"AAMIO_SERIAL_PORT": "COM7", "AAMIO_SERIAL_BAUD": "9600", "AAMIO_SERIAL_DTR": "off", "AAMIO_SERIAL_RTS": "on"})
    assert module.open_port(settings, both) is both.port
    assert both.asked[:2] == ("COM7", 9600) and both.asked[2]["do_not_open"] is True
    assert both.port.steps == [("dtr", False), ("rts", True), ("open", None)]
    neither = Library()
    module.open_port(module.Settings({"AAMIO_SERIAL_PORT": "COM7"}), neither)
    assert neither.port.steps == [("open", None)], "left out, the lines are the driver's to set"

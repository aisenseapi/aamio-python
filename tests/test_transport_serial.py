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

from loopback_ports import free_tcp_port as free_port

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
    # A batched startup can already have credit and a queued status. Drain it
    # without waiting, even when there is no need to wait for more credit.
    events = process.poll()
    while process.room() <= 0:
        assert time.monotonic() < until, (process.last_error, events)
        events.extend(process.poll(timeout=0.05))
    return events


def test_first_poll_keeps_the_status_when_start_already_saw_ready(tmp_path):
    # The host can read describe, status and ready together before start returns.
    process = transport(tmp_path / "t")
    status = ("status", "up", "early")
    process.early.append(status)
    process.credit = 1
    assert with_room(process) == [status]
    assert process.poll() == []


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
    assert "AAMIO_SERIAL_PROTOCOL" in MANIFEST["environment"]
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
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_PROTOCOL": "unknown"}, "AAMIO_SERIAL_PROTOCOL"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_PROTOCOL": "tagged", "AAMIO_SERIAL_DIRECT": "1"}, "AAMIO_SERIAL_PROTOCOL"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_BAUD": "fast"}, "AAMIO_SERIAL_BAUD is the port's speed"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_BAUD": "0"}, "AAMIO_SERIAL_BAUD is the port's speed"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_MAX_FRAME": "9"}, "AAMIO_SERIAL_MAX_FRAME is the largest frame"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_MAX_FRAME": "65536"}, "AAMIO_SERIAL_MAX_FRAME is the largest frame"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_MAX_FRAME": "64.5"}, "AAMIO_SERIAL_MAX_FRAME is the largest frame"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_RATE": "0"}, "AAMIO_SERIAL_RATE is bytes a second"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_RATE": "nan"}, "AAMIO_SERIAL_RATE is bytes a second"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_ANSWER": "0"}, "AAMIO_SERIAL_ANSWER is seconds the modem has"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_ANSWER": "26"}, "AAMIO_SERIAL_ANSWER is seconds the modem has"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_LATE": "0"}, "AAMIO_SERIAL_LATE is seconds after a TX"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_LATE": "soon"}, "AAMIO_SERIAL_LATE is seconds after a TX"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_LATE": "12"}, "AAMIO_SERIAL_LATE is more than AAMIO_SERIAL_ANSWER"),
    ({"AAMIO_SERIAL_PORT": "COM99", "AAMIO_SERIAL_ANSWER": "5", "AAMIO_SERIAL_LATE": "4"}, "AAMIO_SERIAL_LATE is more than AAMIO_SERIAL_ANSWER"),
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


@pytest.mark.parametrize("tagged", [False, True])
def test_three_refusals_in_a_row_say_the_medium_is_down_and_give_no_room(tmp_path, modem, tagged):
    """The modem has the port and refuses every frame, as when the radio link to the other end is gone: each frame used a
    try of its message, and the message was unknown within a minute while a message on the other side waited queued
    (field round 3, 16 December 2026). At the third refusal in a row down is said, before that frame is answered."""
    there = modem(answers="err", tagged=tagged)
    process = transport(tmp_path / "t", port=there.url, **({"protocol": "tagged"} if tagged else {}))
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        seen = []
        for frame in (FRAME, OTHER):
            seen += with_room(process)
            assert sent(process, frame)[:2] == ("not_sent", "send_failed")
        assert not any(event[0] == "status" and event[1] == "down" for event in seen)
        seen += with_room(process)
        frame_id = process.send(FRAME)
        events = until_event(process, lambda event: event[0] == "status" and event[1] == "down")
        down = next(event for event in events if event[0] == "status" and event[1] == "down")
        assert "refused 3 frames in a row" in down[2] and "channel busy" in down[2], down
        while process.status(frame_id) == "waiting":
            process.poll(timeout=0.05)
        assert process.status(frame_id) == "not_sent"
        until = time.monotonic() + 2
        while time.monotonic() < until:
            process.poll(timeout=0.05)
            assert process.room() <= 0, "no room after the third refusal"
        assert len(there.taken) == 3
    finally:
        process.stop()


def test_a_txok_between_refusals_starts_the_count_again(tmp_path, modem):
    there = modem(answers="err")
    process = transport(tmp_path / "t", port=there.url)
    seen = []
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        for answers in ("err", "err", "ok", "err", "err", "ok"):
            there.answers = answers
            seen += with_room(process)
            assert sent(process, FRAME)[0] == ("sent" if answers == "ok" else "not_sent")
            seen += process.poll(timeout=0.05)
        assert not any(event[0] == "status" and event[1] == "down" for event in seen), seen
        seen += with_room(process)
    finally:
        process.stop()


def test_a_modem_that_does_not_answer_in_time_is_a_frame_not_sent_and_says_what_is_not_known(tmp_path, modem):
    there = modem(answers="silent")
    process = transport(tmp_path / "t", port=there.url, answer=1, late=2)
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        with_room(process)
        began = time.monotonic()
        status, reason, _ = sent(process, FRAME)
        assert (status, reason) == ("not_sent", "send_failed") and 0.9 <= time.monotonic() - began < 8
        assert "did not answer within 1 seconds: whether the frame went is not known" in process.last_error[2]
        assert there.taken == [FRAME]
        # The timeout ends the core's wait for this frame. The modem can still answer it.
        assert process.room() <= 0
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


def test_through_a_modem_the_next_frame_waits_for_this_one_s_time_at_the_rate(tmp_path, modem):
    # A modem answers TXOK when it has the frame, not when the air has carried it. One that sent the next at once lost
    # frames without a TXERR (the field test of 9 December 2026, Zigbee from a C6 modem).
    there = modem()
    process = transport(tmp_path / "t", port=there.url, rate=100)
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        with_room(process)
        began = time.monotonic()
        assert sent(process, FRAME)[0] == "sent"
        # 22 bytes at 100 a second: the slot is free again only when the medium has had the time to carry them.
        assert 0.2 <= time.monotonic() - began < 5
        with_room(process)
        assert sent(process, OTHER)[0] == "sent"
        assert there.lines == ["TX " + b64url(FRAME), "TX " + b64url(OTHER)]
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

    def hello(self, state_dir):
        self.write({"t": "hello", "aamio_addon": 3, "aamio": {"version": "0.0.0-test", "runtime": "python"}, "state_dir": str(state_dir)})

    def send(self, frame_id, frame):
        self.write({"t": "send", "id": frame_id, "to": None, "frame": b64url(frame), "deadline_ms": 30000})

    def wait_for(self, wanted, seconds=20, after=0):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            with self.lock:
                found = [message for message in self.said[after:] if wanted(message)]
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


@pytest.mark.parametrize("link_ack", [0, 1])
def test_a_line_of_talk_that_begins_as_an_answer_does_is_not_the_answer(tmp_path, modem, link_ack):
    """TXOKAY was taken for TXOK: sent was said of the frame, and with link_ack that the medium had confirmed it,
    before the modem's TXERR came (a review of 5 December 2026)."""
    there = modem(answers="talk_then_err")
    logged = []
    process = transport(tmp_path / "t", log=logged.append, port=there.url, link_ack=link_ack)
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        with_room(process)
        status, reason, frame_id = sent(process, FRAME)
        assert (status, reason) == ("not_sent", "send_failed") and "the modem said TXERR channel busy" in process.last_error[2]
        assert not process.frames[frame_id].get("link_ack")
        until = time.monotonic() + 10
        while not any("modem: TXOKAY heard 12" in line for line in logged) and time.monotonic() < until:
            time.sleep(0.05)
        assert any(line == "transport serial: aamio-serial: modem: TXOKAY heard 12" for line in logged), logged
        # And the two answers themselves are what they were.
        there.answers = "ok"
        with_room(process)
        status, _reason, went = sent(process, OTHER)
        assert status == "sent"
        if link_ack:
            until = time.monotonic() + 5
            while not process.frames[went].get("link_ack") and time.monotonic() < until:
                process.poll(timeout=0.05)
            assert process.frames[went].get("link_ack") is True
        there.answers = "err"
        with_room(process)
        assert sent(process, FRAME)[:2] == ("not_sent", "send_failed")
    finally:
        process.stop()


@pytest.mark.parametrize("link_ack", [0, 1])
def test_an_answer_later_than_twice_its_time_is_still_the_answer_to_its_own_frame(tmp_path, modem, link_ack):
    """After a TX without an answer the transport waited as long again, and then gave the modem the next frame. A TXOK
    that came later than that was taken for the next frame's, which the modem refused: sent was said, and with link_ack
    that the medium had confirmed it, of a frame that never went (a review of 5 December 2026)."""
    there = modem(answers="hold")
    logged = []
    process = transport(tmp_path / "t", log=logged.append, port=there.url, answer=1, link_ack=link_ack)
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        with_room(process)
        began = time.monotonic()
        assert sent(process, FRAME)[:2] == ("not_sent", "send_failed")
        # When the answer is as late again as it may be, the transport says why nothing goes.
        seen = until_event(process, lambda event: event[:2] == ("status", "down"))
        down = next(event for event in seen if event[:2] == ("status", "down"))
        assert "the modem has not answered a frame given" in down[2] and "do not say which frame" in down[2] and time.monotonic() - began >= 1.9
        until = time.monotonic() + 1.5
        while time.monotonic() < until:
            process.poll(timeout=0.1)
        assert process.room() <= 0 and there.taken == [FRAME], "no frame is given to a modem that owes an answer"
        # Now the answer to the first frame comes, more than three times late, and the modem refuses what comes after.
        there.answers = "err"
        there.release.set()
        until_event(process, lambda event: event[:2] == ("status", "up"))
        with_room(process)
        status, reason, frame_id = sent(process, OTHER)
        assert (status, reason) == ("not_sent", "send_failed") and "the modem said TXERR channel busy" in process.last_error[2]
        assert not process.frames[frame_id].get("link_ack") and there.taken == [FRAME, OTHER]
        until = time.monotonic() + 10
        while not any("answered after the 1 seconds it has: TXOK" in line for line in logged) and time.monotonic() < until:
            time.sleep(0.05)
        assert any("answered after the 1 seconds it has: TXOK" in line for line in logged), logged
    finally:
        process.stop()


@pytest.mark.parametrize("boundary", ["late_deadline", "reopen_before_timeout", "reopen_after_timeout"])
def test_an_outstanding_modem_answer_blocks_the_next_frame_across_a_deadline_or_reopen(tmp_path, modem, boundary):
    """A stays unanswered while B is queued. Only A's old TXOK can release B, whose own answer is TXERR."""
    there = modem(answers="silent")
    settings = {"answer": 10 if boundary == "reopen_before_timeout" else 1}
    if boundary == "late_deadline":
        settings["late"] = 2
    spoken = Spoken(tmp_path, port=there.url, link_ack=1, **settings)
    try:
        spoken.hello(tmp_path)
        spoken.wait_for(lambda m: m.get("t") == "ready")
        spoken.send("a", FRAME)
        assert there.wait_for_frames(1) == [FRAME]
        first_tx = time.monotonic()

        if boundary != "reopen_before_timeout":
            failure = spoken.wait_for(lambda m: m.get("t") == "error" and m.get("id") == "a")[0]
            assert failure["code"] == "send_failed" and "did not answer" in failure["message"]
        if boundary == "late_deadline":
            time.sleep(max(0, first_tx + settings["late"] + 0.3 - time.monotonic()))
        else:
            # Disconnect the port but keep the modem alive with A's reply still buffered inside it.
            there.connection.shutdown(socket.SHUT_RDWR)
            assert there.connected(count=2), "the transport did not reopen the modem port"
            # Down is said again with the reason that holds now: the port is back, and it is the answer that is owed.
            owed = spoken.wait_for(lambda m: m.get("t") == "status" and "still owed" in (m.get("reason") or ""))[0]
            assert owed["state"] == "down", owed
            failure = spoken.wait_for(lambda m: m.get("t") == "error" and m.get("id") == "a")[0]
            assert failure["code"] == "send_failed"

        check_rejected_frame_after_old_reply(spoken, there, initial_readies=1)
    finally:
        spoken.stop()


def test_a_new_transport_process_waits_for_the_reply_owed_to_the_previous_one(tmp_path, modem):
    there = modem(answers="silent")
    first = Spoken(tmp_path, port=there.url, link_ack=1, answer=1)
    try:
        first.hello(tmp_path)
        first.wait_for(lambda m: m.get("t") == "ready")
        first.send("a", FRAME)
        assert there.wait_for_frames(1) == [FRAME]
        failure = first.wait_for(lambda m: m.get("id") == "a")[0]
        assert failure["t"] == "error" and "did not answer" in failure["message"]
        first.process.kill()
        first.process.wait(10)
    finally:
        first.stop()

    # The old answer has the time the modem has to answer, on the port this start opened: here it comes well within it.
    again = Spoken(tmp_path, port=there.url, link_ack=1, answer=20)
    try:
        again.hello(tmp_path)
        assert there.connected(count=2)
        time.sleep(1.5)  # longer than a turn of the wait: a start that did not wait for the old answer has gone on by now
        with again.lock:
            assert not any(m.get("t") == "ready" for m in again.said), again.said
        check_rejected_frame_after_old_reply(again, there, initial_readies=0)
    finally:
        again.stop()


def test_a_new_transport_process_takes_an_answer_that_never_comes_as_lost_when_the_modems_time_has_passed(tmp_path, modem):
    """The core starts a transport again when it has given no room for a minute. One that waited for good for an answer
    the modem never gives was started again, found its file and waited again, three times, and was then left down:
    nothing went either way until the file was removed by hand, also after aamio was started again (a review of
    5 December 2026)."""
    there = modem(answers="silent")
    first = Spoken(tmp_path, port=there.url, link_ack=1, answer=1)
    try:
        first.hello(tmp_path)
        first.wait_for(lambda m: m.get("t") == "ready")
        first.send("a", FRAME)
        assert there.wait_for_frames(1) == [FRAME]
        first.wait_for(lambda m: m.get("id") == "a")
        first.process.kill()
        first.process.wait(10)
    finally:
        first.stop()
    marker = [path for path in tmp_path.iterdir() if path.name.startswith("serial-pending-")]
    assert len(marker) == 1, "the frame without an answer is written down for the next start"

    again = Spoken(tmp_path, port=there.url, link_ack=1, answer=2)
    try:
        began = time.monotonic()
        again.hello(tmp_path)
        down = again.wait_for(lambda m: m.get("t") == "status")[0]
        assert down["state"] == "down" and "before this start" in down["reason"] and "2 seconds" in down["reason"], down
        assert there.connected(count=2), "the modem has the connection of this start"
        # What the modem hears meanwhile comes in, and no room is given before the modem's time has passed.
        there.hear(FRAME + b"x")
        again.wait_for(lambda m: m.get("t") == "received")
        again.wait_for(lambda m: m.get("t") == "ready" and m["credit"] > 0)
        assert 1.9 <= time.monotonic() - began <= 12
        with again.lock:
            said = [(m["t"], m.get("state")) for m in again.said if m.get("t") in ("status", "ready")]
        assert said == [("status", "down"), ("status", "up"), ("ready", None)], said
        assert not marker[0].exists(), "taken as lost: the file is gone"
        # The old answer after all, while no frame waits: nobody waited for it, and the next frame gets its own.
        there.say("TXOK old A")
        there.hear(FRAME + b"y")
        again.wait_for(lambda m: m.get("t") == "received" and m["frame"] == b64url(FRAME + b"y"))
        there.answers = "err"
        again.send("b", OTHER)
        refused = again.wait_for(lambda m: m.get("id") == "b")
        assert refused == [{"t": "error", "id": "b", "code": "send_failed", "message": "the modem said TXERR channel busy"}], refused
        there.answers = "ok"
        again.send("c", FRAME + b"c")
        again.wait_for(lambda m: m.get("id") == "c" and m["t"] == "link_ack")
        assert there.taken == [FRAME, OTHER, FRAME + b"c"]
    finally:
        again.stop()

def test_legacy_debt_still_holds_when_a_restarted_transport_cannot_open_the_port(tmp_path, modem):
    """Reopening USB does not discharge an untagged reply still held by the modem."""
    there = modem(answers="silent")
    first = Spoken(tmp_path, port=there.url, link_ack=1, answer=1)
    try:
        first.hello(tmp_path)
        first.wait_for(lambda m: m.get("t") == "ready")
        first.send("a", FRAME)
        assert there.wait_for_frames(1) == [FRAME]
        first.wait_for(lambda m: m.get("id") == "a")
        first.process.kill()
        first.process.wait(10)
    finally:
        first.stop()

    there.go_away()
    again = Spoken(tmp_path, port=there.url, link_ack=1, answer=3)
    try:
        again.hello(tmp_path)
        down = again.wait_for(lambda m: m.get("t") == "status")[0]
        assert down["state"] == "down" and "does not open" in down["reason"], down
        time.sleep(4)  # longer than the answer has, with no port to hear it on
        with again.lock:
            assert not any(m.get("t") == "ready" for m in again.said), again.said
        there.listen()
        assert there.connected(count=2, seconds=20), "the transport did not open the port that came back"
        # The port is open when the transport says so, not when the connection is taken: pyserial empties what came in
        # while it opens, and an RX that came then was lost, and this test with it, now and then on Windows.
        again.wait_for(lambda m: m.get("t") == "status" and "is open, and the answer" in m.get("reason", ""))
        check_rejected_frame_after_old_reply(again, there, initial_readies=0)
    finally:
        again.stop()

def test_an_answered_frame_with_a_locked_marker_withholds_room_until_cleanup_succeeds(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SERIAL))
    from aamio_serial.transport import Modem as Transport, Settings

    transport = Transport()
    transport.settings = Settings({"AAMIO_SERIAL_PORT": "loop://"})
    transport.port = object()
    transport.pending_file = tmp_path / "pending"
    transport.pending_file.touch()
    transport.tx_state = "waiting"
    events = []
    transport.say = events.append

    def locked(path, *, missing_ok=False):
        assert path == transport.pending_file
        raise PermissionError("file in use")

    with monkeypatch.context() as temporarily:
        temporarily.setattr(pathlib.Path, "unlink", locked)
        transport.retire_answer()
        transport.ready()
        assert transport.pending_file.exists()
        assert [m.get("state") for m in events] == ["down"]

    transport.settle()
    transport.ready()
    assert not transport.pending_file.exists()
    assert [(m["t"], m.get("state")) for m in events] == [("status", "down"), ("status", "up"), ("ready", None)]
    assert events[-1]["credit"] == 1


def check_rejected_frame_after_old_reply(spoken, there, initial_readies):
    # B is already queued while A's TXOK is outstanding. RX shows that the current port can carry data.
    spoken.send("b", OTHER)
    there.hear(FRAME + b"x")
    spoken.wait_for(lambda m: m.get("t") == "received")
    with spoken.lock:
        readies_before_ack = [m for m in spoken.said if m.get("t") == "ready" and m["credit"] > 0]
    frames_before_ack = list(there.taken)
    there.say("TXOK old A")
    assert there.wait_for_frames(2) == [FRAME, OTHER]
    # B was queued already and now occupies the single slot. Resuming after A must not advertise another credit.
    there.hear(FRAME + b"y")
    spoken.wait_for(lambda m: m.get("t") == "received" and m["frame"] == b64url(FRAME + b"y"))
    with spoken.lock:
        assert len([m for m in spoken.said if m.get("t") == "ready" and m["credit"] > 0]) == initial_readies
    there.say("TXERR refused B")
    outcome = spoken.wait_for(lambda m: m.get("id") == "b")[0]
    assert outcome == {"t": "error", "id": "b", "code": "send_failed", "message": "the modem said TXERR refused B"}
    there.answers = "ok"
    spoken.send("c", FRAME + b"c")
    spoken.wait_for(lambda m: m.get("id") == "c" and m["t"] == "link_ack")
    with spoken.lock:
        assert not any(m.get("id") == "b" and m["t"] in ("sent", "link_ack") for m in spoken.said)
    assert there.taken == [FRAME, OTHER, FRAME + b"c"]
    assert frames_before_ack == [FRAME] and len(readies_before_ack) == initial_readies, "no TX or new credit before A's reply"


@pytest.mark.parametrize("boundary", ["timeout", "reopen", "restart"])
def test_tagged_answers_apply_only_to_their_attempt_even_when_the_core_reuses_the_id_and_frame(tmp_path, modem, boundary):
    there = modem(answers="silent", tagged=True)
    spoken = Spoken(tmp_path, port=there.url, protocol="tagged", answer=2, link_ack=1)
    try:
        spoken.hello(tmp_path)
        spoken.wait_for(lambda m: m["t"] == "ready")
        spoken.send("same", FRAME)
        assert there.wait_for_frames(1) == [FRAME]
        old_tag = there.lines[0].split()[1]
        with spoken.lock:
            cursor = len(spoken.said)

        if boundary == "restart":
            # Abruptly kill the old transport with A still outstanding. The new core reuses its ID.
            spoken.process.kill()
            spoken.process.wait(10)
            spoken.stop()
            spoken = Spoken(tmp_path, port=there.url, protocol="tagged", answer=2, link_ack=1)
            spoken.hello(tmp_path)
            cursor = 0
            assert there.connected(count=2)
        else:
            if boundary == "reopen":
                there.connection.shutdown(socket.SHUT_RDWR)
            error = spoken.wait_for(lambda m: m["t"] == "error" and m.get("id") == "same", after=cursor)[0]
            assert error["code"] == "send_failed"
            if boundary == "reopen":
                assert there.connected(count=2)
        spoken.wait_for(lambda m: m["t"] == "ready" and m["credit"] > 0, after=cursor)
        with spoken.lock:
            cursor = len(spoken.said)

        spoken.send("same", FRAME)
        assert there.wait_for_frames(2) == [FRAME, FRAME]
        new_tag = there.lines[1].split()[1]
        assert new_tag != old_tag
        assert [line.split() for line in there.lines] == [
            ["TXID", old_tag, b64url(FRAME)], ["TXID", new_tag, b64url(FRAME)]
        ]
        assert all(re.fullmatch("[0-9a-f]{32}", tag) for tag in (old_tag, new_tag))

        # Old, unsolicited, untagged and malformed responses interleaved with valid RX must not settle this TX.
        for line in ("TXOKID " + old_tag, "TXERRID " + old_tag + " old error",
                     "TXOK 22 10", "TXERR old error", "TXOKID", "TXOKID " + new_tag[:-1],
                     "TXOKID " + new_tag + "0", "TXOKIDx " + new_tag, "TXERRID nonsense"):
            there.say(line)
        there.hear(OTHER)
        spoken.wait_for(lambda m: m["t"] == "received" and m["frame"] == b64url(OTHER), after=cursor)
        with spoken.lock:
            outcomes = [m for m in spoken.said[cursor:] if m.get("id") == "same"]
        assert outcomes == [], outcomes
        there.say("TXERRID " + new_tag + " channel busy")
        refused = spoken.wait_for(lambda m: m.get("id") == "same", after=cursor)[0]
        assert refused["t"] == "error" and refused["code"] == "send_failed" and "channel busy" in refused["message"], refused

        # A fresh command succeeds only on its own ID, even when the previous modem ACK is duplicated.
        spoken.send("third", OTHER)
        assert there.wait_for_frames(3) == [FRAME, FRAME, OTHER]
        third = there.lines[2].split()[1]
        assert third not in (old_tag, new_tag)
        there.say("TXERRID " + new_tag + " duplicate")
        there.say("TXOKID " + third + " 32 12")
        spoken.wait_for(lambda m: m.get("id") == "third" and m["t"] == "link_ack")
        with spoken.lock:
            assert [m["t"] for m in spoken.said if m.get("id") == "third"] == ["sent", "link_ack"]
        assert not list(tmp_path.glob("serial-pending-*"))
    finally:
        spoken.stop()


def test_tagged_mode_never_replays_a_frame_as_legacy_on_an_old_modem(tmp_path, modem):
    there = modem()  # understands only TX
    process = transport(tmp_path / "t", port=there.url, protocol="tagged", answer=1)
    try:
        process.start("0.0.0-test", "python", str(tmp_path / "t"))
        with_room(process)
        for _ in range(2):
            assert sent(process, FRAME)[:2] == ("not_sent", "send_failed")
            with_room(process)
        assert len(there.lines) == 2 and all(line.startswith("TXID ") for line in there.lines)
        assert there.taken == []
    finally:
        process.stop()


def test_tagged_work_preserves_the_legacy_debt_of_the_same_port(tmp_path, modem):
    there = modem(answers="silent")
    legacy = Spoken(tmp_path, port=there.url)
    try:
        legacy.hello(tmp_path)
        legacy.wait_for(lambda m: m["t"] == "ready")
        legacy.send("old", FRAME)
        assert there.wait_for_frames(1) == [FRAME]
        legacy.process.kill()
        legacy.process.wait(10)
    finally:
        legacy.stop()
    marker, = tmp_path.glob("serial-pending-*")

    # Simulate dual-protocol firmware. Tagged success has no bearing on the pending, legacy TX.
    there.tagged = True
    there.answers = "ok"
    tagged = transport(tmp_path, port=there.url, protocol="tagged")
    try:
        tagged.start("0.0.0-test", "python", str(tmp_path))
        with_room(tagged)
        status, _, frame_id = sent(tagged, FRAME)
        assert status == "sent" and not tagged.frames[frame_id].get("link_ack")
        assert marker.exists()
    finally:
        tagged.stop()

    there.tagged = False
    there.answers = "silent"
    # Twenty seconds for the old answer, so the start does not take it as lost while this is tried.
    again = Spoken(tmp_path, port=there.url, answer=20)
    try:
        again.hello(tmp_path)
        again.wait_for(lambda m: m["t"] == "status" and m["state"] == "down")
        assert there.connected(count=3), "the modem has the connection of this start"
        there.say("TXOKID " + there.lines[1].split()[1])
        there.hear(OTHER)
        again.wait_for(lambda m: m["t"] == "received")
        with again.lock:
            assert not any(m["t"] == "ready" for m in again.said)
        assert marker.exists()
        there.say("TXERR old attempt")
        again.wait_for(lambda m: m["t"] == "ready")
        assert not marker.exists()
    finally:
        again.stop()


# ------------------------------------------------------------------ a cancel, and the hand-over to the driver

MODES = {
    "legacy": {"AAMIO_SERIAL_PORT": "loop://", "AAMIO_SERIAL_ANSWER": "1"},
    "tagged": {"AAMIO_SERIAL_PORT": "loop://", "AAMIO_SERIAL_ANSWER": "1", "AAMIO_SERIAL_PROTOCOL": "tagged"},
    "direct": {"AAMIO_SERIAL_PORT": "loop://", "AAMIO_SERIAL_DIRECT": "1"},
}


class DriverPort:
    """A port as the transport's sending half sees it: the lines the driver takes, in order, and the modem's answer to
    each, given through the transport's own reading of a line. on_write runs while the driver holds a line."""

    def __init__(self, transport, mode, short=False, on_write=None):
        self.transport, self.mode, self.short, self.on_write = transport, mode, short, on_write
        self.lines = []
        self.closed = False

    def write(self, line):
        if self.on_write is not None:
            self.on_write(line)
        if self.closed:
            raise OSError("the port is closed")
        self.lines.append(line)
        if self.short:
            return len(line) - 1
        if self.mode == "legacy":
            self.transport.line("TXOK")
        elif self.mode == "tagged":
            self.transport.line("TXOKID " + line.decode("ascii").split()[1])
        return len(line)

    def close(self):
        self.closed = True


def bare_transport(tmp_path, mode, monkeypatch):
    """The transport's own code without its threads: the settings of one mode, and what it says, kept."""
    monkeypatch.syspath_prepend(str(SERIAL))
    from aamio_serial.transport import Modem as Transport, Settings

    transport = Transport()
    transport.settings = Settings(MODES[mode])
    if mode == "legacy":
        transport.pending_file = tmp_path / "serial-pending-test"
    transport.said_lines = []
    transport.say = transport.said_lines.append
    return transport


class CancelOnFirstRelease:
    """The transport's lock for the port, which gives the core's cancel when it is let go of the first time. In send,
    that is when the transport has looked for a cancel once and recorded the answer the frame would owe, and has not
    handed the frame over yet."""

    def __init__(self, transport, frame_id):
        self.lock, self.transport, self.frame_id, self.done = transport.link, transport, frame_id, False

    def __enter__(self):
        return self.lock.__enter__()

    def __exit__(self, *raised):
        result = self.lock.__exit__(*raised)
        if not self.done:
            self.done = True
            self.transport.cancel(self.frame_id)
        return result


@pytest.mark.parametrize("mode", sorted(MODES))
def test_a_cancel_after_the_first_look_and_before_the_hand_over_holds_the_frame_back(tmp_path, monkeypatch, mode):
    """The transport looked for a cancel once, before it recorded the answer the frame would owe. A cancel after that
    look was kept and not heeded: the frame was written and reported sent (a review of 5 December 2026). Contract 3,
    B3.2: a cancel before the frame is handed over holds it back, and nothing goes out."""
    transport = bare_transport(tmp_path, mode, monkeypatch)
    port = transport.port = DriverPort(transport, mode)
    transport.given("f-1")
    transport.link = CancelOnFirstRelease(transport, "f-1")
    outcome = transport.send("f-1", {"frame": b64url(FRAME)})
    assert outcome == {"t": "error", "id": "f-1", "code": "cancelled", "message": "cancelled before it was given to the modem: nothing was sent"}
    assert port.lines == [] and not transport.is_own(FRAME), "nothing was written, and no echo is waited for"
    assert (transport.tx_state, transport.tx_id) == ("idle", None), "an answer is owed for a frame that was not written"
    if mode == "legacy":
        assert not transport.pending_file.exists(), "the record of an owed answer stayed"


@pytest.mark.parametrize("short", [False, True], ids=["whole write", "short write"])
@pytest.mark.parametrize("mode", sorted(MODES))
def test_a_cancel_that_comes_once_the_frame_is_handed_over_is_too_late_and_the_outcome_answers_it(tmp_path, monkeypatch, mode, short):
    """Contract 3, B3.2: a cancel that comes as the frame is sent is too late. It is not kept, the frame is written once,
    and what the write and the modem say answers it: sent, or send_failed for a write the driver took only part of."""
    transport = bare_transport(tmp_path, mode, monkeypatch)
    port = transport.port = DriverPort(transport, mode, short=short, on_write=lambda line: transport.cancel("f-1"))
    transport.given("f-1")
    outcome = transport.send("f-1", {"frame": b64url(FRAME)})
    assert len(port.lines) == 1 and port.lines[0].split()[-1] == b64url(FRAME).encode("ascii"), port.lines
    if short:
        assert (outcome["t"], outcome["code"]) == ("error", "send_failed") and "short serial write" in outcome["message"], outcome
        assert port.closed
    else:
        assert outcome == {"t": "sent", "id": "f-1"}
    assert not transport.was_cancelled("f-1"), "a cancel that came too late was kept"
    assert transport.is_own(FRAME), "the frame was written, and its echo is not known"


@pytest.mark.parametrize("mode", sorted(MODES))
def test_a_cancel_and_a_stop_while_the_driver_holds_a_frame_wait_for_nothing(tmp_path, monkeypatch, mode):
    """A driver that does not take the line, as one held up by flow control, holds the write up to its timeout. The
    cancel the core gives then is too late, and it returns at once, so the stop that comes next is read at once. The
    stop closes the port, and the write ends with send_failed. A cancel never waits for the driver."""
    transport = bare_transport(tmp_path, mode, monkeypatch)
    entered, closed = threading.Event(), threading.Event()

    def held(line):
        entered.set()
        assert closed.wait(10), "the port was not closed"

    port = transport.port = DriverPort(transport, mode, on_write=held)
    transport.given("f-1")
    outcomes = []
    sender = threading.Thread(target=lambda: outcomes.append(transport.send("f-1", {"frame": b64url(FRAME)})), daemon=True)
    sender.start()
    assert entered.wait(10), "the frame did not reach the driver"
    began = time.monotonic()
    transport.cancel("f-1")
    assert time.monotonic() - began < 0.5, "the cancel waited for the driver"
    # What run does with a stop: the transport is stopping, and the port is closed under the held write.
    transport.stopping = True
    port.close()
    closed.set()
    sender.join(10)
    assert not sender.is_alive(), "the write did not end when the port was closed"
    assert (outcomes[0]["t"], outcomes[0]["code"]) == ("error", "send_failed"), outcomes
    assert port.lines == [] and not transport.was_cancelled("f-1")


def test_an_id_the_core_gives_again_after_its_frame_was_answered_starts_afresh(tmp_path, monkeypatch):
    """Ids start at f-1 in each process of the core, and the same id may come again: a frame handed over and answered,
    and one cancelled, leave nothing behind that holds the next frame with that id."""
    transport = bare_transport(tmp_path, "legacy", monkeypatch)
    port = transport.port = DriverPort(transport, "legacy")
    transport.given("f-1")
    assert transport.send("f-1", {"frame": b64url(FRAME)}) == {"t": "sent", "id": "f-1"}
    transport.done_with("f-1")
    transport.given("f-1")
    transport.link = CancelOnFirstRelease(transport, "f-1")
    assert transport.send("f-1", {"frame": b64url(OTHER)})["code"] == "cancelled", "the cancel of the new f-1 was taken as too late"
    transport.done_with("f-1")
    transport.given("f-1")
    assert transport.send("f-1", {"frame": b64url(OTHER)}) == {"t": "sent", "id": "f-1"}, "the new f-1 was taken as cancelled"
    assert port.lines == [("TX %s\n" % b64url(FRAME)).encode("ascii"), ("TX %s\n" % b64url(OTHER)).encode("ascii")]

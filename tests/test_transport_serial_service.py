"""The serial transport in the runtime: two homes with a modem each exchange messages with aamio.at out of reach.

As aamio serve runs it: the core starts the transport from its manifest, and passes it only the variables the manifest
lists, taken from the service's own environment. The two modems are tests/serial_modem.py joined as an air: what one is
given with TX, the other says with RX. The service is at http://127.0.0.1:9, where nobody answers: what arrives came
through the modems.
"""

import os
import pathlib
import sys
import threading
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
SERIAL = ROOT / "addons" / "serial" / "src"
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(SERIAL))
sys.path.insert(0, str(ROOT / "tests"))

from aamio import addons, mcp_server, transport_host, transports
from aamio.runtime import Runtime
from serial_modem import Modem, Wire

pytest.importorskip("serial", reason="pyserial, which the transport reaches the modem with")

NOWHERE = "http://127.0.0.1:9"


@pytest.fixture
def serial_env(tmp_path, monkeypatch):
    """serial named in AAMIO_ADDONS, the transports' folders under tmp_path, and the packages on the path a child process gets."""
    monkeypatch.syspath_prepend(str(SERIAL))
    monkeypatch.setenv("AAMIO_ADDONS", "aamio_serial")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(SRC), str(SERIAL)]))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    for key in [key for key in os.environ if key.startswith("AAMIO_SERIAL_")] + ["AAMIO_HOST"]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(addons, "_home", None)
    monkeypatch.setattr(addons, "_cache", {})
    return tmp_path


@pytest.fixture
def air():
    """Two modems that hear each other."""
    one, other = Modem(), Modem()
    one.join(other)
    yield one, other
    one.close()
    other.close()


def pair(folder, modems, **settings):
    """Two homes, each the other's partner over serial, each with its modem and the same settings."""
    a = Runtime(home=str(folder / "a"), host=NOWHERE, archive=False)
    b = Runtime(home=str(folder / "b"), host=NOWHERE, archive=False)
    a.partner_add("b", b.keys.public)
    b.partner_add("a", a.keys.public)
    transports.bind(a, "b", "serial")
    transports.bind(b, "a", "serial")
    extra = {"AAMIO_SERIAL_" + key.upper(): str(value) for key, value in settings.items()}
    a.transport_service().environ = dict(os.environ, AAMIO_SERIAL_PORT=modems[0].url, **extra)
    b.transport_service().environ = dict(os.environ, AAMIO_SERIAL_PORT=modems[1].url, **extra)
    return a, b


def test_two_homes_with_a_modem_each_a_message_each_way_with_the_service_out_of_reach(serial_env, air):
    a, b = pair(serial_env, air, max_frame=240, rate=20000)
    try:
        # B as serve runs it: a listener, which cannot reach its inbox, and the transports beside it.
        b.start(require_inbox=False)
        sent = a.send("b", "hei gjennom modemet")
        assert sent["status"] == "confirmed" and sent["via"] == "serial" and sent["to"] == "b", sent
        got = b.read(wait=10)
        assert [message["body"].get("text") for message in got] == ["hei gjennom modemet"], got
        assert got[0]["channel"] == "serial" and got[0]["verified"] is True and got[0]["known_contact"] is True

        # The answer goes back through the same two modems, from the runtime that listens, as a model sends it.
        answered = mcp_server.dispatch(b, "aamio_send", {"to": "a", "text": "svar til A", "re": got[0]["sha256"]})
        said = answered["structuredContent"]
        assert answered["isError"] is False and said["status"] == "confirmed" and said["via"] == "serial", said
        back = a.read(wait=10)
        assert [message["body"].get("text") for message in back] == ["svar til A"], back
        assert a.outbox == {} and b.outbox == {}, "nothing went to the HTTPS outbox"
        # Every frame either modem was given is a frame as contract 3 makes them, and none is larger than the setting.
        frames = air[0].taken + air[1].taken
        assert frames and all(frame[:2] == b"AF" and 10 <= len(frame) <= 240 for frame in frames)
        row = next(item for item in transports.listing(b)["transports"] if item["name"] == "serial")
        assert row["medium"] == "serial" and row["permissions"] == ["serial", "radio"]
    finally:
        a.close()
        b.close()


@pytest.mark.parametrize("echo", [False, True])
def test_two_homes_on_a_line_straight_to_each_other_a_message_each_way(serial_env, echo):
    """No modem: a cable, or radio modules that pass on what they are given. With echo, each end also gets back what it
    wrote, as some adapters do on one pair of wires, and lets its own frames go."""
    wire = Wire(echo=echo)
    a, b = pair(serial_env, wire.ends, direct=1, max_frame=240)
    try:
        b.start(require_inbox=False)
        sent = a.send("b", "hei over kabelen")
        assert sent["status"] == "confirmed" and sent["via"] == "serial", sent
        got = b.read(wait=10)
        assert [message["body"].get("text") for message in got] == ["hei over kabelen"], got
        assert got[0]["channel"] == "serial" and got[0]["verified"] is True and got[0]["encrypted"] is True
        answered = mcp_server.dispatch(b, "aamio_send", {"to": "a", "text": "svar over kabelen", "re": got[0]["sha256"]})
        said = answered["structuredContent"]
        assert answered["isError"] is False and said["status"] == "confirmed" and said["via"] == "serial", said
        back = a.read(wait=10)
        assert [message["body"].get("text") for message in back] == ["svar over kabelen"], back
        # Nothing but frames heard went into the line, from either end: nobody is there to answer a TX.
        lines = wire.ends[0].lines + wire.ends[1].lines
        assert lines and all(line.startswith("RX ") for line in lines), lines[:3]
    finally:
        a.close()
        b.close()
        wire.close()


def test_with_nothing_set_but_the_port_a_sealed_message_goes_in_frames_of_64_bytes(serial_env, air):
    """The careful corner the transport starts in: 64 bytes a frame and 200 bytes a second, as the slowest modem takes."""
    a, b = pair(serial_env, air)
    try:
        b.start(require_inbox=False)
        # A send waits as long as the medium needs, which the transport's rate tells the core.
        sent = a.send("b", "liten")
        assert sent["status"] == "confirmed" and sent["via"] == "serial", sent
        got = b.read(wait=20)
        assert [message["body"].get("text") for message in got] == ["liten"], got
        assert got[0]["encrypted"] is True
        frames = air[0].taken
        assert len(frames) > 4 and max(len(frame) for frame in frames) == 64, [len(frame) for frame in frames]
    finally:
        a.close()
        b.close()


def test_a_tagged_modem_that_loses_an_answer_keeps_working_without_restarting_the_transport(serial_env, air, monkeypatch):
    """One tagged TX vanishes, while all subsequent attempts, including the retry, can be acknowledged."""
    for modem in air:
        modem.tagged = True
    monkeypatch.setattr(transport_host, "HANG_ROOM_SECONDS", 3)
    a, b = pair(serial_env, air, max_frame=240, rate=20000, answer=1, protocol="tagged")
    logged = []
    a.log = logged.append
    sender = threading.Thread(target=lambda: a.send("b", "to"), daemon=True)
    try:
        a.start(require_inbox=False)
        b.start(require_inbox=False)
        assert a.send("b", "en")["status"] == "confirmed"
        assert [message["body"].get("text") for message in b.read(wait=10)] == ["en"]

        taken = len(air[0].taken)
        air[0].answers = "silent"
        sender.start()
        until = time.monotonic() + 10
        while len(air[0].taken) == taken and time.monotonic() < until:
            time.sleep(0.005)
        air[0].answers = "ok"
        assert len(air[0].taken) == taken + 1, "one TX was taken and is never answered"

        # Nobody intervenes. The next attempt has its own ID, and reaches B.
        got = b.read(wait=40)
        assert [message["body"].get("text") for message in got] == ["to"], (got, logged)
        said = [line for line in logged if "transport serial" in line]
        assert not any("started again" in line or "stays down" in line for line in said), said
        assert air[0].lines and all(line.startswith("TXID ") for line in air[0].lines), air[0].lines
        answered = b.send("a", "tre")
        assert answered["status"] == "confirmed", (answered, said)
        assert [message["body"].get("text") for message in a.read(wait=10)] == ["tre"]
        assert not list((serial_env / "state").rglob("serial-pending-*")), "no answer is owed any more"
    finally:
        sender.join(60)
        a.close()
        b.close()


def test_an_answer_the_modem_never_gives_stops_the_transport_for_a_while_and_not_for_good(serial_env, air, monkeypatch):
    """As aamio serve runs it. A's modem takes one TX and never answers it, and answers as before from then on. The core
    starts a transport again when it has given no room for a minute, here three seconds. The transport waited for good
    for that answer, and wrote it down so that a new start waited too: the core started it three times and left it
    down, and nothing went either way, also after aamio was started again, until a file was removed by hand (a review
    of 5 December 2026)."""
    monkeypatch.setattr(transport_host, "HANG_ROOM_SECONDS", 3)
    a, b = pair(serial_env, air, max_frame=240, rate=20000, answer=1)
    logged = []
    a.log = logged.append
    sender = threading.Thread(target=lambda: a.send("b", "to"), daemon=True)
    try:
        a.start(require_inbox=False)
        b.start(require_inbox=False)
        assert a.send("b", "en")["status"] == "confirmed"
        assert [message["body"].get("text") for message in b.read(wait=10)] == ["en"]

        taken = len(air[0].taken)
        air[0].answers = "silent"
        sender.start()
        until = time.monotonic() + 10
        while len(air[0].taken) == taken and time.monotonic() < until:
            time.sleep(0.005)
        air[0].answers = "ok"
        assert len(air[0].taken) == taken + 1, "one TX was taken and is never answered"

        # Nobody does anything. The core starts the transport again, once, and the message that was on its way arrives.
        got = b.read(wait=40)
        assert [message["body"].get("text") for message in got] == ["to"], (got, logged)
        said = [line for line in logged if "transport serial" in line]
        # Started again once, and never left down. Since 0.7.17 a transport that said down itself, as the modem's silence
        # makes it here, is started again as a reported outage, and the log says "retry in" (field finding 11).
        again = [line for line in said if "started again" in line or "retry in" in line]
        assert len(again) == 1 and not any("stays down" in line for line in said), said
        assert sum("taken as lost, and frames are given again" in line for line in said) == 1, said
        answered = b.send("a", "tre")
        assert answered["status"] == "confirmed", (answered, said)
        assert [message["body"].get("text") for message in a.read(wait=10)] == ["tre"]
        assert not list((serial_env / "state").rglob("serial-pending-*")), "no answer is owed any more"
    finally:
        if sender.ident is not None:
            sender.join(60)
        a.close()
        b.close()


def test_a_medium_that_refuses_every_frame_holds_the_message_until_it_carries_again(serial_env, air, monkeypatch):
    """As aamio serve runs it. A's modem has the port and refuses every frame, as when the radio link to B is gone. Each
    try of a message used one, and with four tries the message was unknown in eight seconds and never sent again (field
    round 3, 16 December 2026). Now the transport says down after three refusals in a row, the core starts it again
    after a pause, and the message, still waiting in the queue, goes when the modem carries again."""
    from aamio import carrier as carrier_module

    original = carrier_module.Carrier.__init__

    def four_tries(self, *args, **kwargs):
        kwargs["tries"] = 4
        original(self, *args, **kwargs)

    monkeypatch.setattr(carrier_module.Carrier, "__init__", four_tries)
    monkeypatch.setattr(transport_host, "HANG_ROOM_SECONDS", 3)
    monkeypatch.setattr(transports, "RETRY_DOWN_AFTER", (10, 10, 10, 10, 10))
    a, b = pair(serial_env, air, max_frame=240, rate=20000)
    logged = []
    a.log = logged.append
    sender = threading.Thread(target=lambda: a.send("b", "to"), daemon=True)
    try:
        a.start(require_inbox=False)
        b.start(require_inbox=False)
        assert a.send("b", "en")["status"] == "confirmed"
        assert [message["body"].get("text") for message in b.read(wait=10)] == ["en"]

        air[0].answers = "err"
        taken = len(air[0].taken)
        sender.start()
        until = time.monotonic() + 30
        while len(air[0].taken) < taken + 3 and time.monotonic() < until:
            time.sleep(0.05)
        assert len(air[0].taken) == taken + 3, "three tries, each refused"
        # Past the four tries of two seconds each the message had: nothing more is given while the transport is down.
        time.sleep(8)
        assert len(air[0].taken) == taken + 3, [line for line in logged if "transport serial" in line]

        air[0].answers = "ok"
        got = b.read(wait=40)
        said = [line for line in logged if "transport serial" in line]
        assert [message["body"].get("text") for message in got] == ["to"], (got, said)
        until = time.monotonic() + 30
        while time.monotonic() < until and [row["outcome"] for row in a.transport_service().outbox()] != ["confirmed", "confirmed"]:
            time.sleep(0.1)
        assert [row["outcome"] for row in a.transport_service().outbox()] == ["confirmed", "confirmed"], said
        assert any("retry in" in line for line in said) and not any("stays down" in line for line in said), said
    finally:
        if sender.ident is not None:
            sender.join(60)
        a.close()
        b.close()

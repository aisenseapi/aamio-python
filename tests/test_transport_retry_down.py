"""B2 and field finding 11: a transport that runs and says its medium is gone is started again for as long as the owner
runs, after 1, 5, 30, 60 and then 120 seconds, and never counted as a crash. In the field round of 15 December 2026 a
serial port came back after 4 min 28 s, and the transport had been left down for good after its third stop. An exit, a
line the contract does not allow and a queue that stalled before the down still count, three in ten minutes and down.

The real service, carrier, line reader, timers and room; only the start of the process, the clock and the discovery of
bindings are replaced.
"""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from aamio import transports
from aamio.transport_host import TransportProcess


DOWN = b'{"t":"status","state":"down","reason":"unavailable"}'
UP = b'{"t":"status","state":"up","reason":"back"}'
READY = b'{"t":"ready","credit":1,"sends_read":0}'


@pytest.fixture
def make_service(monkeypatch, tmp_path):
    clock = SimpleNamespace(now=1000)
    monotonic = lambda: clock.now
    monkeypatch.setattr(transports, "time", SimpleNamespace(monotonic=monotonic))
    monkeypatch.setattr(transports, "working_folder", lambda *args: str(tmp_path))
    started, services, logged = [], [], []

    def start(process, *args):
        started.append(clock.now)
        process.clock = monotonic
        process.properties = {"max_frame_up": 240}

    monkeypatch.setattr(TransportProcess, "start", start)

    def make(name="serial"):
        runtime = SimpleNamespace(home=str(tmp_path), log=logged.append)
        service = transports.Service(runtime)
        services.append(service)
        service.environ = {}
        manifest = SimpleNamespace(medium=name, start_module="fake", __version__="1", environment=[])
        service.manifests = lambda: {name: manifest}
        service.wanted = lambda: [name]
        service.known_for = lambda name: []
        service._addresses_for = lambda *args: {}
        service.carry = lambda: SimpleNamespace(unconfirmed=lambda: [])
        service.start(background=False)

        def advance(seconds=0, *lines):
            clock.now += seconds
            for line in lines:
                service.running[name]["process"].lines.put(("line", line) if line else ("closed", None))
            service.pump(timeout=0)

        return service, started, advance, logged

    yield make
    for service in services:
        service.stop()


@pytest.mark.parametrize("name", ["serial", "lan"])
@pytest.mark.parametrize("queued", [False, True])
def test_a_reported_outage_is_retried_for_good_and_only_a_new_ready_gives_room(make_service, name, queued):
    """No setting and no medium of its own: every transport. Seven outages in a row, past the three a crash allows, each
    one started again after its pause; then up alone is not enough, a new ready is; and after ten quiet minutes the
    pause is short again."""
    service, started, advance, _ = make_service(name)
    for attempt, delay in enumerate([1, 5, 30, 60, 120, 120, 120], 1):
        entry = service.running[name]
        if queued:
            entry["carrier"].queue.append([[b"pending"], None, None, [], False, None])
        advance(0, DOWN)
        advance(59, DOWN)
        assert entry["process"] is not None
        advance(1)
        assert entry["process"] is None and entry["crashes"] == []
        advance(delay - 1)
        assert len(started) == attempt and service.status()[name] == "down: retry in 1 seconds"
        advance(1)
        assert len(started) == attempt + 1, service.status()
    advance(0, DOWN, UP)
    assert service.status()[name] == "down: waiting for ready after reconnect"
    advance(0, READY)
    assert service.status()[name] == "up"
    assert service.running[name]["process"].room() == 1
    advance(601, DOWN)
    advance(60)
    advance(1)
    assert len(started) == 9, "after ten quiet minutes the first retry is one second again"


@pytest.mark.parametrize("line", [UP, b'{"t":"status","state":"up"}'])
def test_only_ready_may_log_the_up_line_that_startup_waits_for(make_service, line):
    service, _, advance, logged = make_service("lan")
    advance(0, DOWN, line)
    assert service.status()["lan"] == "down: waiting for ready after reconnect"
    assert service.running["lan"]["process"].room() == 0
    assert not any("transport lan: up" in row for row in logged), logged
    advance(0, READY)
    assert service.status()["lan"] == "up"
    assert service.running["lan"]["process"].room() == 1
    assert [row for row in logged if "transport lan: up" in row] == ["transport lan: up"]


def test_status_says_when_the_next_try_is(make_service):
    service, _, advance, logged = make_service()
    advance(0, DOWN)
    assert service.status()["serial"] == "down: reported by transport"
    advance(60)
    assert service.status()["serial"] == "down: retry in 1 seconds"
    assert logged[-1].startswith("transport serial: down: transport_down") and logged[-1].endswith("retry in 1 seconds")
    advance(1)
    advance(0, DOWN)
    advance(60)
    advance(2)
    assert service.status()["serial"] == "down: retry in 3 seconds"


@pytest.mark.parametrize("name", ["serial", "lan"])
@pytest.mark.parametrize("failure", ["closed", "invalid", "no_room"])
def test_a_real_failure_still_stops_it_for_good_after_three(make_service, name, failure):
    """An exit, a line the contract does not allow and frames that waited for room no ready gave, with no down said:
    crashes as before, three in ten minutes and it stays down until aamio starts again."""
    service, started, advance, _ = make_service(name)
    for seconds in [0, 1, 5]:
        advance(seconds)
        if failure == "no_room":
            service.running[name]["carrier"].queue.append([[b"pending"], None, None, [], False, None])
            advance()
            advance(60)
        else:
            advance(0, DOWN)
            advance(1, None if failure == "closed" else b"bad")
    advance(1200)
    assert len(started) == 3 and "stopped 3 times" in service.status()[name]


def test_stopping_during_the_pause_starts_nothing(make_service):
    service, started, advance, _ = make_service()
    advance(0, DOWN)
    advance(60)
    service.stop()
    advance(1200)
    assert len(started) == 1


def test_unbinding_during_the_pause_starts_nothing(make_service):
    service, started, advance, _ = make_service()
    advance(0, DOWN)
    advance(60)
    service.wanted = lambda: []
    advance(1200)
    assert len(started) == 1 and service.status() == {}


def test_a_reported_outage_neither_adds_nor_clears_real_crashes(make_service):
    service, started, advance, _ = make_service()
    advance(0, None)
    advance(1)
    advance(0, DOWN)
    advance(60)
    advance(1)
    assert len(started) == 3 and len(service.running["serial"]["crashes"]) == 1, service.status()
    advance(0, None)
    advance(5)
    assert len(started) == 4, service.status()
    advance(0, None)
    advance(1200)
    assert len(started) == 4 and "stopped 3 times" in service.status()["serial"]


def test_a_queue_that_stalled_before_the_down_counts_as_a_crash(make_service):
    service, started, advance, _ = make_service()
    for seconds in [0, 1, 5]:
        advance(seconds)
        service.running["serial"]["carrier"].queue.append([[b"pending"], None, None, [], False, None])
        advance()
        advance(2, DOWN)
        advance(60)
    advance(1200)
    assert len(started) == 3 and "stopped 3 times" in service.status()["serial"]


class Ended:
    """A transport process that has ended: poll gives its exit code, and its streams close."""
    stdin = stdout = stderr = SimpleNamespace(close=lambda: None)

    def poll(self):
        return 0

    def wait(self, timeout=None):
        return 0

    def kill(self):
        pass


def test_a_down_said_as_a_frame_is_answered_is_an_outage_and_not_a_stall(make_service):
    """One frame at a time: the next frame of a message waits for room while the one before is out. aamio-serial says down
    and then answers that frame when the modem has refused three in a row, and the wait that began before the down was
    taken for a stall of its own: a crash, and three of them left it down for good (16 December 2026). An answer shows
    the transport moves, so frames wait from it."""
    service, _, advance, _ = make_service()
    advance(0, READY)
    service.running["serial"]["carrier"].queue.append([[b"first", b"second"], None, None, [], False, None])
    advance(1)
    process = service.running["serial"]["process"]
    assert process.waiting_for_room_since == 1001, "the second frame waits while the first is out"
    advance(2, DOWN, b'{"t":"error","id":"f-1","code":"send_failed","message":"the modem said TXERR channel busy"}')
    advance(60)
    entry = service.running["serial"]
    assert entry["process"] is None and entry["crashes"] == [] and entry["outage"] is not None, entry


def test_a_process_that_ended_after_it_said_down_counts_as_a_crash(make_service):
    """It said down and then exited before its last line was read: an exit, so a crash, in Python as in Node and PHP,
    and never a reported outage started again for good."""
    service, started, advance, _ = make_service()
    advance(0, DOWN)
    service.running["serial"]["process"].process = Ended()
    advance(60)
    entry = service.running["serial"]
    assert entry["process"] is None and len(entry["crashes"]) == 1 and entry["outage"] is None


def test_an_unreadable_profile_keeps_it_down_with_the_reason(make_service):
    service, started, advance, _ = make_service()
    advance(0, DOWN)
    advance(60)

    def broken():
        raise ValueError("broken profile")

    service.carry = broken
    advance(1)
    advance(1200)
    assert len(started) == 2 and "broken profile" in service.status()["serial"]


def test_the_serial_modem_comes_back_in_the_fourth_window(make_service, monkeypatch):
    """The lines aamio-serial's own Modem.hear writes while its port is away and when it is back, given to the real host
    on the virtual clock: started at 0, 61, 126 and 216 s, and up with room when the port opens."""
    path = Path(__file__).resolve().parents[1] / "addons/serial/src/aamio_serial/transport.py"
    spec = importlib.util.spec_from_file_location("serial_outage_test", path)
    serial = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(serial)

    def from_modem(available):
        modem = serial.Modem()
        modem.settings = serial.Settings({"AAMIO_SERIAL_PORT": "simulated"})
        lines = []
        closed = []
        modem.say = lambda row: lines.append(json.dumps(row).encode())

        def open_fake(*args):
            if not available:
                raise OSError("unavailable")
            return SimpleNamespace(close=lambda: closed.append(True))

        def stop(*args):
            modem.stopping = True

        monkeypatch.setattr(serial, "open_port", open_fake)
        # Stop at the first wait for the next open, or after ready: no physical port, input, output or sleep.
        modem.sleep = stop
        modem.read = stop
        modem.hear()
        assert len(closed) == int(available)
        return lines

    service, starts, advance, _ = make_service()
    for wait in (1, 5, 30):
        advance(0, *from_modem(False))
        assert service.status()["serial"] == "down: reported by transport"
        advance(60)
        advance(wait)
    assert [t - starts[0] for t in starts] == [0, 61, 126, 216], service.status()
    advance(0, *from_modem(False))
    advance(52, *from_modem(True))
    assert service.status()["serial"] == "up"
    assert service.running["serial"]["process"].room() == serial.CREDIT

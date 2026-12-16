"""Contract 3 in a real Python host. All traffic stays on loopback.

Run once with aamio 0.7.16 to reproduce the old outage limit and again with
0.7.17 for recovery. A pass on 0.7.16 documents the limit, not recovery.
Set AAMIO_LOOPDEMO_REALTIME=1 before collection to add the 268 s wall test.
"""

import os
import socket
import time
from contextlib import ExitStack
from types import SimpleNamespace

import pytest

import aamio
from aamio import addons, transports
from aamio.runtime import Runtime
from aamio.transport_host import TransportProcess


NAME = "loopdemo"
LEGACY = aamio.__version__ == "0.7.16"


def udp_port(stack):
    sock = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    sock.bind(("127.0.0.1", 0))
    sock.settimeout(5)
    return sock


@pytest.fixture
def pair(tmp_path, monkeypatch):
    """Two private homes, two reserved UDP ports, the actual manifest and bindings."""
    def offline(self):
        raise OSError("test with the inbox offline")

    monkeypatch.setattr(Runtime, "ensure_inbox", offline)
    monkeypatch.setattr(addons, "_home", None)
    monkeypatch.setattr(addons, "_cache", {})
    for key in list(os.environ):
        if key.startswith("AAMIO_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("AAMIO_ADDONS", "aamio_loopdemo")
    for key in ("LOCALAPPDATA", "XDG_STATE_HOME", "HOME"):
        monkeypatch.setenv(key, str(tmp_path / "state"))
    with ExitStack() as stack:
        local, peer = udp_port(stack), udp_port(stack)
        left, right = local.getsockname()[1], peer.getsockname()[1]
        a = Runtime(home=str(tmp_path / "a"), host="http://127.0.0.1:9")
        stack.callback(a.close)
        b = Runtime(home=str(tmp_path / "b"), host="http://127.0.0.1:9")
        stack.callback(b.close)
        for owner, partner, key, port, other in ((a, "b", b.keys.public, left, right),
                                                  (b, "a", a.keys.public, right, left)):
            owner.partner_add(partner, key)
            transports.bind(owner, partner, NAME)
            owner.transport_service().environ = dict(
                os.environ, AAMIO_LOOPDEMO_PORT=str(port), AAMIO_LOOPDEMO_PEER=str(other)
            )
        yield a, b, local, peer


def until(done, step, diagnostic):
    """The child and this timeout always run on real time."""
    deadline = time.monotonic() + 8
    while not done():
        if time.monotonic() >= deadline:
            pytest.fail(f"timed out waiting for loopdemo: {diagnostic()}")
        step()


def test_sealed_round_trip_with_the_inbox_offline(pair):
    a, b, local, peer = pair
    for owner, sock in ((a, local), (b, peer)):
        sock.close()
        service = owner.transport_service().start(background=False)
        until(lambda: service.status().get(NAME) == "up", service.pump, service.status)
        service.start(background=True)

    for sender, recipient, source, dest, text in (
        (a, b, "a", "b", "På vei " + "ø" * 800),  # larger than one 1200-byte frame
        (b, a, "b", "a", "Mottatt ✓"),
    ):
        sent = sender.send(dest, text)
        assert (sent["status"], sent["via"], sent["profile"]) == ("confirmed", NAME, "sealed"), sent
        message, = recipient.read(wait=5)
        assert (message["channel"], message["sender"], message["from_key"]) == (NAME, source, sender.keys.public)
        assert message["sha256"] == sent["sha256"]
        assert all(message[field] is True for field in ("encrypted", "signed", "verified", "known_contact"))
        assert message["body"]["text"] == text
        assert recipient.read(wait=0) == []


def test_host_credit_and_binary_frames_after_reconnect(pair, monkeypatch):
    a, _, local, peer = pair
    address, remote = local.getsockname(), f"loopdemo:{peer.getsockname()[1]}"
    service = a.transport_service().start(background=False)
    proc = service.running[NAME]["process"]
    assert isinstance(proc, TransportProcess), service.status()
    events = []

    def wait_for(done):
        until(done, lambda: events.extend(proc.poll(timeout=0.05)), lambda: (events, list(proc.last_words)))

    wait_for(lambda: proc.down_since is not None)
    assert proc.medium == NAME and proc.properties["max_frame_up"] == 1200
    assert proc.room() == 0 and proc.send(b"too early") is None
    # Observe each real line, even when up and ready arrive in the same poll.
    take = proc._take
    on_up = []

    def observe(item):
        rows = take(item)
        if any(row[:2] == ("status", "up") for row in rows):
            on_up.append((proc.after_down, proc.room()))
        return rows

    monkeypatch.setattr(proc, "_take", observe)
    local.close()
    wait_for(lambda: proc.room() == 1)
    assert on_up == [(True, 0)]
    assert proc.readied and not proc.after_down and proc.here == [f"loopdemo:{address[1]}"]
    for frame, destination in ((b"\x00", None), (bytes(range(240)) * 5, remote)):
        fid = proc.send(frame, to=destination)
        assert fid and proc.room() == 0 and proc.send(b"no credit") is None
        assert peer.recvfrom(2048) == (b"LD1" + frame, address)
        peer.sendto(b"LD1" + frame, address)
        wait_for(lambda: proc.room() == 1 and ("answer", fid) in events and ("received", remote, frame) in events)
        assert proc.status(fid) == "sent" and not proc.frames[fid].get("link_ack")
        assert proc.sends_read == proc.written
    assert proc.written == 2


def test_refused_frames_return_one_credit_and_do_not_reach_udp(pair):
    a, _, local, peer = pair
    address = local.getsockname()
    local.close()
    service = a.transport_service().start(background=False)
    proc = service.running[NAME]["process"]
    assert proc is not None, service.status()

    def wait_for(done):
        until(done, lambda: proc.poll(timeout=0.05), lambda: (proc.frames, list(proc.last_words)))

    wait_for(lambda: proc.room() == 1)
    for frame, options, reason in (
        (b"", {}, "bad_frame"),
        (b"x" * 1201, {}, "too_large"),
        (b"wrong peer", {"to": f"loopdemo:{address[1]}"}, "bad_address"),
        (b"expired", {"deadline_ms": 0}, "deadline"),
    ):
        fid = proc.send(frame, **options)
        assert fid and proc.room() == 0
        wait_for(lambda: proc.room() == 1 and proc.status(fid) != "waiting")
        assert proc.status(fid) == "not_sent" and proc.frames[fid]["reason"] == reason
        assert proc.sends_read == proc.written
    fid = proc.send(b"first valid frame")
    assert peer.recvfrom(2048) == (b"LD1first valid frame", address)
    wait_for(lambda: proc.room() == 1 and proc.status(fid) == "sent")


@pytest.fixture
def outage(pair, monkeypatch):
    """Keep the port busy. Only advance the host's deadlines, never the child's clock."""
    a, _, local, _ = pair
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(transports, "time", SimpleNamespace(monotonic=lambda: clock.now, time=time.time, sleep=time.sleep))
    service = a.transport_service().start(background=False)
    entry = service.running[NAME]

    def advance(seconds):
        clock.now += seconds
        service.pump(timeout=0)

    def down():
        proc = entry["process"]
        assert isinstance(proc, TransportProcess), service.status()
        until(lambda: proc.down_since is not None, service.pump, service.status)
        # Real time for startup, including the describe timeout. Freeze only
        # once the real status down has arrived, even if it came with describe.
        reported, started = proc.down_since, clock.now
        proc.clock = lambda: reported + (clock.now - started)
        assert service.status()[NAME] == "down: reported by transport"
        assert proc.room() == 0 and proc.process.poll() is None
        return proc

    def expire():
        proc = down()
        advance(59.75)
        assert entry["process"] is proc and proc.process.poll() is None
        advance(0.25)
        assert entry["process"] is None and proc.process.poll() == 0

    def retry(delay):
        assert entry["next"] == clock.now + delay
        if not LEGACY:
            assert service.status()[NAME] == f"down: retry in {delay} seconds"
        advance(delay - 0.25)
        assert entry["process"] is None
        if not LEGACY:
            assert service.status()[NAME] == "down: retry in 1 seconds"
        advance(0.25)
        assert entry["process"] is not None, service.status()

    return SimpleNamespace(service=service, entry=entry, clock=clock, down=down, local=local,
                           advance=advance, expire=expire, retry=retry)


def assert_stays_stopped(test):
    test.local.close()
    test.advance(1200)
    assert test.entry["process"] is None and len(test.entry["crashes"]) == 3
    assert "stopped 3 times" in test.service.status()[NAME]


def test_field_outage_at_268_seconds(outage):
    """The medium returns at 4m28s. Legacy hosts have already given up at 186s."""
    o = outage
    for index, (start, delay) in enumerate(((0, 1), (61, 5), (126, 30)), 1):
        assert o.clock.now == start
        o.expire()
        assert len(o.entry["crashes"]) == (index if LEGACY else 0)
        if LEGACY and index == 3:
            assert o.clock.now == 186
            o.advance(82)
            assert_stays_stopped(o)
            return
        o.retry(delay)
    assert o.clock.now == 216
    proc = o.down()
    o.advance(52)
    assert o.clock.now == 268 and proc.room() == 0
    o.local.close()
    until(lambda: o.service.status().get(NAME) == "up", o.service.pump, o.service.status)
    assert o.entry["process"] is proc and proc.room() == 1 and not proc.after_down


def test_retry_ceiling_or_legacy_stop(outage):
    o = outage
    for index, delay in enumerate((1, 5, 30, 60, 120, 120), 1):
        o.expire()
        if LEGACY and index == 3:
            assert_stays_stopped(o)
            return
        o.retry(delay)
    assert not LEGACY and o.entry["crashes"] == []
    o.down()


@pytest.mark.parametrize("gap", (599, 600))
def test_ten_minute_window_between_two_stops(outage, gap):
    o = outage
    o.expire()
    # The owner did not pump while the retry was due. The next down lasts
    # 60 s, so the interval between actual stops is exactly gap.
    o.advance(gap - 60)
    o.expire()
    assert o.clock.now == gap + 60
    o.retry(5 if gap < 600 else 1)
    assert len(o.entry["crashes"]) == (1 + int(gap < 600) if LEGACY else 0)


def test_three_real_exits_after_down_still_stop_the_host(outage):
    o = outage
    for index, delay in enumerate((1, 5, None), 1):
        proc = o.down()
        proc.process.kill()
        assert proc.process.wait(timeout=5) != 0
        until(lambda: o.entry["process"] is None, o.service.pump, o.service.status)
        assert len(o.entry["crashes"]) == index
        if delay is not None:
            o.retry(delay)
    assert_stays_stopped(o)


def test_stopping_in_the_pause_cancels_the_restart(outage, monkeypatch):
    o = outage
    o.expire()
    o.service.stop()
    o.local.close()
    monkeypatch.setattr(TransportProcess, "start", lambda *args: pytest.fail("a stopped owner started a transport"))
    o.advance(1200)
    o.service.start(background=False)
    assert o.service.status() == {}


# This additional long run is collected only when explicitly requested.
if os.environ.get("AAMIO_LOOPDEMO_REALTIME") == "1":
    def test_realtime_field_outage(pair):
        """No clock replacement. Log elapsed seconds at each transition."""
        a, _, local, peer = pair
        started = time.monotonic()
        service = a.transport_service().start(background=False)
        entry = service.running[NAME]
        children = []
        previous = None
        released = False

        def elapsed():
            return time.monotonic() - started

        def report(*args):
            print(aamio.__version__, f"{elapsed():.3f}", *args, flush=True)

        while elapsed() < 275:
            if not released and elapsed() >= 268:
                released = True
                local.close()
                report("port released")
            service.pump(timeout=0.05)
            proc = entry["process"]
            state = service.status()[NAME]
            if proc is not None and proc not in children:
                children.append(proc)
            label = (proc, state.split(" in ")[0])
            if label != previous:
                report(state, "starts", len(children), "crashes", len(entry["crashes"]))
                previous = label
            if state == "up":
                assert not LEGACY and released and len(children) == 4
                assert not entry["crashes"] and proc.room() == 1
                fid = proc.send(b"live-268")
                assert peer.recvfrom(1024)[0] == b"LD1live-268"
                until(lambda: proc.status(fid) == "sent" and proc.room() == 1,
                      lambda: proc.poll(timeout=0.05), service.status)
                report("frame arrived, credit 1")
                return
            if LEGACY and released and elapsed() >= 270:
                assert len(children) == 3 and "stopped 3 times" in state and proc is None
                report("still stopped after port released")
                return
            if proc is None:
                time.sleep(0.05)
        pytest.fail(f"no recovery at 275 seconds: {service.status()}")

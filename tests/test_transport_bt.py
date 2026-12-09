"""The transport over Bluetooth (addons/bt), simulated over TCP on 127.0.0.1.

No machine that runs these tests can be relied on to have Bluetooth, and Windows does not connect to its own Bluetooth
address, so AAMIO_BT_SIMULATE puts the same transport on TCP: the records, the connections kept and opened again, the
peers a first ask goes to and every answer to the core are the ones over Bluetooth. Over real Bluetooth the transport
was tried between two machines (see bt_prove in the docs of 18 November 2026).
"""

import importlib.util
import json
import os
import pathlib
import socket
import struct
import sys
import threading
import time

import pytest

from loopback_ports import free_ports

from aamio import carry_state, transport_host
from aamio.carrier import Carrier
from aamio.carry_state import CarryState
from aamio.crypto import Keys
from aamio.transport_host import TransportProcess

ROOT = pathlib.Path(__file__).resolve().parent.parent
BT = ROOT / "addons" / "bt" / "src"
BT_VERSION = json.loads((BT / "aamio_bt" / "aamio-addon.json").read_text(encoding="utf-8"))["version"]
A, B = Keys(bytes(range(32))), Keys(bytes(range(32, 64)))


def bt_process(tmp_path, port, peers=()):
    env = transport_host.environment([], base={key: value for key, value in os.environ.items() if key.upper() in ("PATH", "SYSTEMROOT", "TEMP", "TMP")})
    env.update({"PYTHONPATH": str(BT), "AAMIO_BT_SIMULATE": str(port), "AAMIO_BT_PEERS": ",".join("127.0.0.1:%d" % peer for peer in peers)})
    return TransportProcess("bt", BT_VERSION, [sys.executable, "-u", "-m", "aamio_bt.transport"], str(tmp_path), env)


def wait_for(process, condition, seconds=15):
    """Events until condition holds of them, all of them kept."""
    events, until = [], time.monotonic() + seconds
    while not condition(process, events):
        assert time.monotonic() < until, events
        events.extend(process.poll(timeout=0.05))
    return events


def bt(tmp_path, port, peers=()):
    """A started transport whose channel is open: it opens after hello, and ready says so."""
    tmp_path.mkdir(exist_ok=True)
    process = bt_process(tmp_path, port, peers)
    process.start("0.0.0-test", "python", str(tmp_path))
    wait_for(process, lambda p, events: p.room() > 0)
    return process


def pump_until(carriers, condition, seconds=30):
    until = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < until, [(carrier.refused, carrier.messages) for carrier in carriers]
        for carrier in carriers:
            carrier.pump(timeout=0.01)


def settled(process, frame_id, seconds=15):
    wait_for(process, lambda p, events: p.status(frame_id) != "waiting", seconds)
    return process.status(frame_id), process.frames[frame_id].get("reason")


def test_the_manifest_is_a_transport_over_bluetooth_for_python_on_windows_and_linux():
    manifest = json.loads((BT / "aamio_bt" / "aamio-addon.json").read_text(encoding="utf-8"))
    assert manifest["aamio_addon"] == 3 and manifest["name"] == "bt" and manifest["transport"]["medium"] == "bt"
    assert manifest["transport"]["start"] == {"python": "aamio_bt.transport"}, "PHP and Node have no Bluetooth sockets: a transport for Python alone"
    assert manifest["transport"]["platforms"] == ["linux", "win32"], "Python has no Bluetooth sockets on macOS"
    assert manifest["transport"]["permissions"] == ["bluetooth"]
    assert set(manifest["environment"]) == {"AAMIO_BT_CHANNEL", "AAMIO_BT_PEERS", "AAMIO_BT_SIMULATE"}


@pytest.mark.parametrize("mode", ["readable", "sealed"])
def test_two_homes_over_bluetooth_a_message_each_way_with_its_receipt(tmp_path, mode):
    port_a, port_b = free_ports(2)
    radios = [bt(tmp_path / "a", port_a, [port_b]), bt(tmp_path / "b", port_b, [port_a])]
    try:
        properties = radios[0].properties
        assert (properties["max_frame_up"], properties["addressing"], properties["direction"], properties["medium_encrypts"]) == (8192, "device", "duplex", False)
        profile = carry_state.profile(mode=mode)
        at_a = Carrier(CarryState(A, str(tmp_path / "a" / "carry.json")), radios[0], profile, [B.public_raw], retry_seconds=1.0, ask_retry_seconds=3.0)
        at_b = Carrier(CarryState(B, str(tmp_path / "b" / "carry.json")), radios[1], profile, [A.public_raw], retry_seconds=1.0, ask_retry_seconds=3.0)
        carriers = (at_a, at_b)
        at_a.open(B.public_raw)
        pump_until(carriers, lambda: at_a.open_session(B.public_raw) is not None)
        sent = at_a.send(B.public_raw, at_a.open_session(B.public_raw), "hei over bluetooth".encode())
        pump_until(carriers, lambda: at_a.confirmed(sent) and at_b.inbox)
        at_b.open(A.public_raw)
        pump_until(carriers, lambda: at_b.open_session(A.public_raw) is not None)
        reply = at_b.send(A.public_raw, at_b.open_session(A.public_raw), "svar over bluetooth".encode())
        pump_until(carriers, lambda: at_b.confirmed(reply) and at_a.inbox)
        assert [entry[3] for entry in at_b.inbox] == ["hei over bluetooth".encode()]
        assert [entry[3] for entry in at_a.inbox] == ["svar over bluetooth".encode()]
        assert at_a.refused == [] and at_b.refused == []
    finally:
        for radio in radios:
            radio.stop()


def test_a_frame_comes_from_the_machine_that_sent_it_and_an_answer_goes_back_over_the_same_connection(tmp_path):
    """The first frame goes to the peer; the answer goes to the address it came from, which over TCP is not the port the
    sender listens on, so the sender names itself first and the answer finds the connection there is."""
    port_a, port_b = free_ports(2)
    radios = [bt(tmp_path / "a", port_a, [port_b]), bt(tmp_path / "b", port_b)]
    try:
        first = radios[0].send(b"AF" + bytes(20))
        assert settled(radios[0], first) == ("sent", None)
        heard = wait_for(radios[1], lambda p, events: any(event[0] == "received" for event in events))
        came = next(event for event in heard if event[0] == "received")
        assert came[1] == "bt:127.0.0.1:%d" % port_a and came[2] == b"AF" + bytes(20)
        back = radios[1].send(b"AF" + bytes(21), to=came[1])
        assert settled(radios[1], back) == ("sent", None)
        heard = wait_for(radios[0], lambda p, events: any(event[0] == "received" for event in events))
        assert next(event for event in heard if event[0] == "received")[1:] == ("bt:127.0.0.1:%d" % port_b, b"AF" + bytes(21))
    finally:
        for radio in radios:
            radio.stop()


def test_a_connection_that_broke_is_opened_again(tmp_path):
    port_a, port_b = free_ports(2)
    radios = [bt(tmp_path / "a", port_a, [port_b]), bt(tmp_path / "b", port_b)]
    try:
        assert settled(radios[0], radios[0].send(b"AF" + bytes(20))) == ("sent", None)
        wait_for(radios[1], lambda p, events: any(event[0] == "received" for event in events))
        radios[1].stop()
        radios[1] = bt(tmp_path / "b", port_b)
        outcomes = [settled(radios[0], radios[0].send(b"AF" + bytes(22))) for _ in range(2)]
        assert ("sent", None) in outcomes, outcomes
        heard = wait_for(radios[1], lambda p, events: any(event[0] == "received" for event in events))
        assert any(event[0] == "received" and event[2] == b"AF" + bytes(22) for event in heard)
    finally:
        for radio in radios:
            radio.stop()


def test_a_frame_to_nobody_with_no_peers_and_a_frame_to_an_address_of_another_kind_are_not_sent(tmp_path):
    (port,) = free_ports(1)
    radio = bt(tmp_path / "a", port)
    try:
        assert settled(radio, radio.send(b"AF" + bytes(20))) == ("not_sent", "nowhere"), "Bluetooth has no broadcast"
        assert settled(radio, radio.send(b"AF" + bytes(20), to="lan:127.0.0.1:47474")) == ("not_sent", "bad_address")
        (nobody,) = free_ports(1)
        assert settled(radio, radio.send(b"AF" + bytes(20), to="bt:127.0.0.1:%d" % nobody), seconds=40) == ("not_sent", "send_failed")
    finally:
        radio.stop()


def test_a_probe_opens_nothing_and_sends_no_ready(tmp_path):
    """enable starts the transport to see it describe itself, and it takes nothing of Bluetooth in use (B3)."""
    (port,) = free_ports(1)
    process = bt_process(tmp_path, port)
    try:
        process.start("0.0.0-test", "python", str(tmp_path), probe=True)
        assert process.medium == "bt"
        time.sleep(1.0)
        events = process.poll(timeout=0.1)
        assert process.room() == 0 and not any(event[0] == "status" for event in events), events
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as mine:
            mine.bind(("127.0.0.1", port))
    finally:
        process.stop()


def test_bluetooth_that_cannot_be_opened_is_down_until_it_opens_and_then_up_with_room(tmp_path):
    (port,) = free_ports(1)
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        holder.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    holder.bind(("127.0.0.1", port))
    holder.listen(1)
    process = bt_process(tmp_path, port)
    try:
        process.start("0.0.0-test", "python", str(tmp_path))
        events = wait_for(process, lambda p, seen: any(event[0] == "status" and event[1] == "down" for event in seen))
        assert process.room() <= 0 and "could not be opened" in next(event[2] for event in events if event[0] == "status")
        holder.close()
        events = wait_for(process, lambda p, seen: p.room() > 0, seconds=20)
        assert any(event[0] == "status" and event[1] == "up" for event in events), events
    finally:
        holder.close()
        process.stop()


def test_a_connection_of_another_kind_is_closed_and_nothing_from_it_is_heard(tmp_path):
    (port,) = free_ports(1)
    radio = bt(tmp_path / "a", port)
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as other:
            other.sendall(b"not aamio at all, just noise on the channel")
            other.settimeout(5)
            assert other.recv(100) == b"", "the transport closes a connection that is not its kind"
        # A frame before the machine has named itself has nowhere to be said to come from, and is dropped.
        with socket.create_connection(("127.0.0.1", port), timeout=5) as other:
            other.sendall(b"AB1F" + struct.pack(">H", 22) + b"AF" + bytes(20))
            time.sleep(0.5)
        heard = [event for event in radio.poll(timeout=0.5) if event[0] == "received"]
        assert heard == []
    finally:
        radio.stop()


# ------------------------------------------------------------- through the core

SRC = ROOT / "src"


@pytest.fixture
def bt_env(tmp_path, monkeypatch):
    """bt named in AAMIO_ADDONS, the transports' folders under tmp_path, and the packages on the path a child process gets."""
    from aamio import addons

    monkeypatch.syspath_prepend(str(BT))
    monkeypatch.setenv("AAMIO_ADDONS", "aamio_bt")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(SRC), str(BT)]))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    for key in ("AAMIO_BT_CHANNEL", "AAMIO_BT_PEERS", "AAMIO_BT_SIMULATE", "AAMIO_HOST"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(addons, "_home", None)
    monkeypatch.setattr(addons, "_cache", {})
    return tmp_path


def test_two_homes_over_bluetooth_through_the_core_with_the_service_out_of_reach(bt_env):
    from aamio import mcp_server, transports
    from aamio.runtime import Runtime

    port_a, port_b = free_ports(2)
    a = Runtime(home=str(bt_env / "a"), host="http://127.0.0.1:9", archive=True)
    b = Runtime(home=str(bt_env / "b"), host="http://127.0.0.1:9", archive=True)
    try:
        a.partner_add("b", b.keys.public)
        b.partner_add("a", a.keys.public)
        transports.bind(a, "b", "bt")
        transports.bind(b, "a", "bt")
        a.transport_service().environ = dict(os.environ, AAMIO_BT_SIMULATE=str(port_a), AAMIO_BT_PEERS="127.0.0.1:%d" % port_b)
        b.transport_service().environ = dict(os.environ, AAMIO_BT_SIMULATE=str(port_b), AAMIO_BT_PEERS="127.0.0.1:%d" % port_a)
        b.start(require_inbox=False)
        sent = a.send("b", "hei over bluetooth")
        assert sent["status"] == "confirmed" and sent["via"] == "bt", sent
        got = b.read(wait=10)
        assert [message["body"].get("text") for message in got] == ["hei over bluetooth"], got
        assert got[0]["channel"] == "bt" and got[0]["verified"] is True and got[0]["encrypted"] is True
        answered = mcp_server.dispatch(b, "aamio_send", {"to": "a", "text": "svar over bluetooth", "re": got[0]["sha256"]})
        assert answered["isError"] is False and answered["structuredContent"]["via"] == "bt", answered
        back = a.read(wait=5)
        assert [message["body"].get("text") for message in back] == ["svar over bluetooth"] and back[0]["body"]["re"] == got[0]["sha256"]
        listed = transports.listing(a) if hasattr(transports, "listing") else None
        assert listed is None or any(row.get("name") == "bt" for row in listed.get("transports", []))
    finally:
        a.close()
        b.close()


def test_connections_that_say_nothing_or_leave_a_record_half_done_give_their_places_back(tmp_path):
    """Connections that said nothing and records left half done held all sixteen places for as long as anyone watched
    (a review of 20 November 2026). A connection from another machine says which machine it is within ten seconds,
    and a record that has begun comes whole within ten, or it is closed."""
    (port,) = free_ports(1)
    radio = bt(tmp_path / "a", port)
    held = []
    try:
        for n in range(8):
            held.append(socket.create_connection(("127.0.0.1", port), timeout=5))
        for n in range(8):
            conn = socket.create_connection(("127.0.0.1", port), timeout=5)
            # Introduced, and then a frame begun and never finished.
            conn.sendall(b"AB1H" + struct.pack(">H", 15) + b"127.0.0.1:%05d" % (41000 + n) + b"AB1F" + struct.pack(">H", 100) + bytes(10))
            held.append(conn)
        time.sleep(0.5)
        full = socket.create_connection(("127.0.0.1", port), timeout=5)
        full.settimeout(5)
        assert full.recv(10) == b"", "while sixteen are held, the next one is closed as it comes"
        full.close()
        for conn in held:
            conn.settimeout(15)
            assert conn.recv(10) == b"", "closed when its time was up"
        time.sleep(0.5)
        legit = socket.create_connection(("127.0.0.1", port), timeout=5)
        legit.sendall(b"AB1H" + struct.pack(">H", 15) + b"127.0.0.1:%05d" % 41999)
        legit.settimeout(2)
        with pytest.raises(socket.timeout):
            legit.recv(10)
        legit.close()
    finally:
        for conn in held:
            conn.close()
        radio.stop()


def test_a_seventeenth_connection_from_others_is_closed_while_sixteen_are_open(tmp_path):
    """Anyone in range can open a connection, and each holds a thread in the transport, so there is a most."""
    (port,) = free_ports(1)
    radio = bt(tmp_path / "a", port)
    held = []
    try:
        for n in range(16):
            conn = socket.create_connection(("127.0.0.1", port), timeout=5)
            conn.sendall(b"AB1H" + struct.pack(">H", 15) + b"127.0.0.1:%05d" % (40000 + n))
            held.append(conn)
        time.sleep(0.5)
        extra = socket.create_connection(("127.0.0.1", port), timeout=5)
        extra.settimeout(5)
        assert extra.recv(10) == b"", "the seventeenth is closed as it comes"
        extra.close()
        held.pop().close()
        time.sleep(0.5)
        again = socket.create_connection(("127.0.0.1", port), timeout=5)
        again.settimeout(1)
        with pytest.raises(socket.timeout):
            again.recv(10)
        again.close()
    finally:
        for conn in held:
            conn.close()
        radio.stop()


# ------------------------------------------------------------- the adapter, on Linux

# On Linux an RFCOMM socket bound to any adapter names itself 00:00:00:00:00:00, and a machine whose adapter is not
# connectable opens connections and takes none, and nothing said so (the field test of 9 December 2026, a CardputerZero
# and a Windows laptop). No machine that runs these tests can be relied on to have an adapter, so the transport runs in
# this process with the kernel's answers given, over a socket that names what one names on Linux.

UP, RUNNING, PAGE_SCAN, INQUIRY_SCAN = 1, 4, 8, 16


def in_process(monkeypatch):
    """The transport's module, loaded on its own in this process, over Bluetooth and not simulated."""
    for key in ("AAMIO_BT_CHANNEL", "AAMIO_BT_PEERS", "AAMIO_BT_SIMULATE"):
        monkeypatch.delenv(key, raising=False)
    spec = importlib.util.spec_from_file_location("aamio_bt_transport_in_this_process", BT / "aamio_bt" / "transport.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def device_info(address, flags):
    """The kernel's struct hci_dev_info for one adapter, as HCIGETDEVINFO fills it: the address lowest byte first."""
    raw = struct.pack("=H8s6sI", 0, b"hci0", bytes(reversed(bytes.fromhex(address.replace(":", "")))), flags)
    return raw + bytes(92 - len(raw))


class LinuxSocket:
    """A listening RFCOMM socket as Linux has one: it names 00:00:00:00:00:00, and accept waits until it is closed."""

    def __init__(self):
        self.closed = threading.Event()

    def bind(self, where):
        pass

    def listen(self, backlog):
        pass

    def getsockname(self):
        return ("00:00:00:00:00:00", 5)

    def accept(self):
        self.closed.wait()
        raise OSError("closed")

    def close(self):
        self.closed.set()


def opened(monkeypatch, transport, adapters):
    """The transport opened in this process with the adapters adapters["now"] names, which a test may change, and the
    lines it says."""
    monkeypatch.setattr(transport.socket, "AF_BLUETOOTH", getattr(socket, "AF_BLUETOOTH", 32), raising=False)
    monkeypatch.setattr(transport.socket, "BDADDR_ANY", "00:00:00:00:00:00", raising=False)
    monkeypatch.setattr(transport, "adapters", lambda: adapters["now"])
    monkeypatch.setattr(transport, "WATCH_SECONDS", 0.05)
    machine, lines, server = transport.Bt(), [], LinuxSocket()
    monkeypatch.setattr(machine, "write", lines.append)
    monkeypatch.setattr(machine, "new_socket", lambda: server)
    threading.Thread(target=machine.hear, daemon=True).start()
    return machine, lines, server


def until(condition, seconds=5):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def said(lines, kind):
    return [line for line in lines if line["t"] == kind]


def test_an_adapter_s_address_and_whether_it_takes_new_connections_come_from_the_kernel_s_device_info(monkeypatch):
    transport = in_process(monkeypatch)
    assert transport.device_info(device_info("AA:BB:CC:DD:EE:01", UP | RUNNING)) == ("AA:BB:CC:DD:EE:01", True, False)
    assert transport.device_info(device_info("AA:BB:CC:DD:EE:01", UP | RUNNING | PAGE_SCAN)) == ("AA:BB:CC:DD:EE:01", True, True)
    assert transport.device_info(device_info("AA:BB:CC:DD:EE:01", UP | INQUIRY_SCAN))[2] is False, \
        "page scan is what takes a connection: inquiry scan only answers who is near"
    assert transport.device_info(device_info("AA:BB:CC:DD:EE:01", PAGE_SCAN))[1] is False, "an adapter that is not up"


def test_the_adapters_are_those_the_kernel_lists_each_asked_for_by_its_id_and_one_gone_meanwhile_left_out(monkeypatch):
    transport = in_process(monkeypatch)
    # _IOR('H', 210, int) and _IOR('H', 211, int), as gcc on Linux gave them on 9 December 2026.
    assert (transport.HCI_GET_DEVICE_LIST, transport.HCI_GET_DEVICE_INFO) == (0x800448D2, 0x800448D3)
    kernel = {0: device_info("AA:BB:CC:DD:EE:00", UP | RUNNING | PAGE_SCAN), 3: device_info("AA:BB:CC:DD:EE:03", UP)}
    asked = []

    def ask(request, buffer):
        if request == transport.HCI_GET_DEVICE_LIST:
            assert len(buffer) == 4 + 8 * 16 and struct.unpack_from("=H", buffer)[0] == 16, "room for sixteen asked for"
            struct.pack_into("=H", buffer, 0, 3)
            for n, dev_id in enumerate((0, 7, 3)):
                struct.pack_into("=HxxI", buffer, 4 + 8 * n, dev_id, 0)
            return 0
        assert request == transport.HCI_GET_DEVICE_INFO and len(buffer) == 92
        dev_id = struct.unpack_from("=H", buffer)[0]
        asked.append(dev_id)
        if dev_id not in kernel:
            raise OSError(19, "No such device")
        buffer[:] = kernel[dev_id]
        return 0

    assert transport.listed_adapters(ask) == [("AA:BB:CC:DD:EE:00", True, True), ("AA:BB:CC:DD:EE:03", True, False)]
    assert asked == [0, 7, 3]

    def refused(request, buffer):
        raise OSError(1, "Operation not permitted")

    assert transport.listed_adapters(refused) is None


def test_where_the_kernel_cannot_be_asked_there_are_no_adapters_and_nothing_is_raised(monkeypatch):
    found = in_process(monkeypatch).adapters()
    assert found is None or all(len(adapter) == 3 for adapter in found)
    if sys.platform == "win32":
        assert found is None, "Windows has no HCI sockets, and there the socket names its adapter itself"


def test_on_linux_the_address_is_the_first_adapter_s_that_is_up_and_never_the_zeros_the_socket_names(monkeypatch):
    transport = in_process(monkeypatch)
    monkeypatch.setattr(transport, "adapters", lambda: [("AA:BB:CC:DD:EE:00", False, True), ("AA:BB:CC:DD:EE:01", True, False)])
    machine = transport.Bt()
    assert machine.own_address("00:00:00:00:00:00") == "AA:BB:CC:DD:EE:01"
    assert machine.own_address("aa:bb:cc:dd:ee:09") == "AA:BB:CC:DD:EE:09", "on Windows the socket names its adapter"
    monkeypatch.setattr(transport, "adapters", lambda: None)
    assert machine.own_address("00:00:00:00:00:00") == ""
    machine.server, machine.me = object(), ""
    assert "here" not in machine.ready(), "no address rather than a wrong one"


def test_on_linux_ready_names_the_adapter_and_status_says_when_it_takes_no_new_connections_and_when_it_does_again(monkeypatch):
    """A CardputerZero opened connections and took none until it was made connectable, and nothing said so."""
    transport = in_process(monkeypatch)
    adapters = {"now": [("AA:BB:CC:DD:EE:01", True, False)]}
    machine, lines, server = opened(monkeypatch, transport, adapters)
    try:
        until(lambda: said(lines, "status"))
        assert lines[0]["t"] == "ready" and lines[0]["here"] == ["bt:AA:BB:CC:DD:EE:01"], lines
        first = said(lines, "status")[0]
        assert first["state"] == "up", "frames still go, over the connections this machine opens"
        assert "takes no new connections" in first["reason"] and "connectable" in first["reason"], first
        time.sleep(0.3)
        assert len(said(lines, "status")) == 1, "said once, not on every look"
        adapters["now"] = [("AA:BB:CC:DD:EE:01", True, True)]
        until(lambda: len(said(lines, "status")) == 2)
        again = said(lines, "status")[1]
        assert again["state"] == "up" and "takes new connections again" in again["reason"], again
    finally:
        machine.stopping = True
        server.close()


def test_on_linux_an_address_known_only_after_the_channel_opened_is_said_in_a_new_ready(monkeypatch):
    transport = in_process(monkeypatch)
    adapters = {"now": []}
    machine, lines, server = opened(monkeypatch, transport, adapters)
    try:
        until(lambda: lines)
        assert lines[0]["t"] == "ready" and "here" not in lines[0], "no adapter is up yet"
        adapters["now"] = [("AA:BB:CC:DD:EE:01", True, True)]
        until(lambda: any("here" in line for line in lines))
        assert [line["here"] for line in lines if "here" in line] == [["bt:AA:BB:CC:DD:EE:01"]]
        assert said(lines, "status") == [], "an adapter that takes new connections needs no word"
    finally:
        machine.stopping = True
        server.close()


def test_simulated_the_transport_never_asks_the_kernel_about_adapters(monkeypatch):
    transport = in_process(monkeypatch)
    (port,) = free_ports(1)
    monkeypatch.setenv("AAMIO_BT_SIMULATE", str(port))
    asked = []
    monkeypatch.setattr(transport, "adapters", lambda: asked.append(1) or [("AA:BB:CC:DD:EE:01", True, False)])
    monkeypatch.setattr(transport, "WATCH_SECONDS", 0.05)
    machine, lines = transport.Bt(), []
    monkeypatch.setattr(machine, "write", lines.append)
    threading.Thread(target=machine.hear, daemon=True).start()
    try:
        until(lambda: lines)
        time.sleep(0.3)
        assert lines == [{"t": "ready", "credit": transport.CREDIT, "sends_read": 0, "here": ["bt:127.0.0.1:%d" % port]}]
        assert asked == []
    finally:
        machine.stopping = True
        until(lambda: machine.server is not None)
        machine.server.close()


def test_a_ready_said_from_another_thread_never_says_fewer_sends_read_than_one_before(monkeypatch):
    """The channel opens, and an address is learned, on threads of their own while the main loop reads sends: a ready
    worked out before a send was read, and written after that send's ready, would say fewer, which the core refuses."""
    transport = in_process(monkeypatch)
    machine, lines = transport.Bt(), []
    monkeypatch.setattr(machine, "write", lines.append)
    machine.sends_read = 3
    with machine.out:
        other = threading.Thread(target=machine.say_ready)
        other.start()
        time.sleep(0.2)
        machine.sends_read = 4
    other.join(5)
    assert [line["sends_read"] for line in lines] == [4]

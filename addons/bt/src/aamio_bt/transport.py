"""aamio over Bluetooth: a transport under contract 3 over classic Bluetooth, RFCOMM, with Python's own sockets.

Bluetooth goes from one machine to one other, and has no broadcast. A frame to an address goes to that machine, over a
connection this transport keeps while it lasts and opens again when it broke. A frame to nobody in particular, as the
first ask to a partner whose address is not known yet, goes to every machine named in AAMIO_BT_PEERS. An address is
bt:XX:XX:XX:XX:XX:XX, the other machine's Bluetooth address, and every machine listens on the same channel.

On a connection each record is "AB1", a kind, two bytes of length and the body: H, the address of the machine that
opened the connection, once and first; F, a frame. The transport encrypts and checks nothing: the core seals and
verifies (contract 3, part A). Everyone within range can see that frames go, when and how big they are, and classic
Bluetooth between machines that were never paired encrypts nothing either.

Python has Bluetooth sockets on Windows and Linux, and not on macOS. On 18 November 2026 two Windows machines that were
never paired reached each other this way, both ways; one that had answered nobody in a while answered once its
Bluetooth settings had been opened.

The channel is opened after hello, and never when hello says probe. Bluetooth that is off or missing is said as down
and tried again every five seconds, and said as up with room once the channel opens. Each ready says where this machine
is reached, here: its own Bluetooth address, so a card can carry it and a partner can bind it, and nobody has to name it
in AAMIO_BT_PEERS. Standard error is UTF-8, as contract 3 asks: the system's own words for an error, as Norwegian ones,
came out as replacement characters in the core's log (19 November 2026).

On Linux a socket bound to any adapter names itself 00:00:00:00:00:00, where Windows names the adapter, and a machine
whose adapter is not connectable opens connections and takes none (the field test of 9 December 2026, a CardputerZero
and a Windows laptop). There the address comes from the kernel's HCI device info, as hciconfig reads it without
privileges, and ready names none rather than a wrong one while none is known. The adapter is looked at every
WATCH_SECONDS: an address known only then is said in a new ready, and status says when the adapter stops or starts
taking new connections, as up both times, since frames still go over the connections this machine opens.

    AAMIO_BT_CHANNEL   the RFCOMM channel this transport listens and connects on, 5 if left out
    AAMIO_BT_PEERS     the Bluetooth addresses a frame to nobody in particular goes to, comma separated
    AAMIO_BT_SIMULATE  for tests only: TCP on 127.0.0.1 instead of Bluetooth, listening on the port it names;
                       addresses and peers are then 127.0.0.1:PORT
"""

import base64
import json
import os
import re
import select
import socket
import struct
import sys
import threading
import time

NAME, VERSION = "bt", "0.1.1"
MAGIC = b"AB1"
CREDIT = 32
MAX_FRAME = 8192
CHANNEL = 5
RETRY_SECONDS = 5.0
CONNECT_SECONDS = 10.0
CONNECT_TRIES = 2
# Connections at once: anyone in range can open one, and each holds a thread here, so more are closed as they come.
CONNECTIONS_MOST = 16
# A connection another machine opened says which machine it is within this, and a record that has begun comes whole
# within this, or the connection is closed and its place is free. Connections that said nothing and records left half
# done held all sixteen places for as long as anyone watched (a review of 20 November 2026). A connection that has
# introduced itself may stay quiet: an answer may come over it later.
INTRO_SECONDS = 10.0
RECORD_SECONDS = 10.0
POLL_SECONDS = 1.0
# Bytes a second, from the tests between two machines: 42 to 64 KB/s.
RATE = 40_000
ADDRESS = re.compile(r"[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}")
SIMULATED = re.compile(r"127\.0\.0\.1:[0-9]{1,5}")
# The adapter on Linux, from the kernel (see the top of this file).
NOBODY = "00:00:00:00:00:00"
HCI_GET_DEVICE_LIST = 0x800448D2   # _IOR('H', 210, int)
HCI_GET_DEVICE_INFO = 0x800448D3   # _IOR('H', 211, int), filling a struct hci_dev_info of 92 bytes
HCI_DEVICES_MOST = 16
HCI_UP, HCI_PAGE_SCAN = 0, 3       # bits of its flags: up, and page scan, which is what lets another machine connect
WATCH_SECONDS = 10.0
NOT_TAKEN = ("Bluetooth is open as %s, and this machine takes no new connections: its adapter is not connectable, so "
             "another machine cannot open a connection to it and answers only over one this machine opened. Make it "
             "connectable while it should be reached, as btmgmt connectable on does as root, or discoverable for a "
             "while with bluetoothctl discoverable on")
TAKEN_AGAIN = "Bluetooth is open as %s, and this machine takes new connections again"


def note(text):
    print("aamio-bt: " + text, file=sys.stderr, flush=True)


def device_info(raw):
    """(address, up, takes new connections) from the kernel's struct hci_dev_info, whose address is lowest byte first."""
    address = ":".join("%02X" % byte for byte in reversed(raw[10:16]))
    flags = struct.unpack_from("=I", raw, 16)[0]
    return address, bool(flags >> HCI_UP & 1), bool(flags >> HCI_PAGE_SCAN & 1)


def adapters():
    """Each Bluetooth adapter on Linux, in the kernel's order, as device_info gives it; None where the kernel cannot be
    asked, as on Windows, where the socket names its adapter itself. One that went away meanwhile is left out."""
    try:
        import fcntl
        sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)
    except (ImportError, AttributeError, OSError):
        return None
    try:
        return listed_adapters(lambda request, buffer: fcntl.ioctl(sock.fileno(), request, buffer))
    finally:
        sock.close()


def listed_adapters(ask):
    """The adapters the kernel lists, each asked for by its id, with ask(request, buffer) filling the buffer as ioctl
    does; None when the kernel lists none at all."""
    listed = bytearray(struct.pack("=H", HCI_DEVICES_MOST) + bytes(2 + 8 * HCI_DEVICES_MOST))
    try:
        ask(HCI_GET_DEVICE_LIST, listed)
    except OSError:
        return None
    found = []
    for n in range(min(struct.unpack_from("=H", listed)[0], HCI_DEVICES_MOST)):
        # struct hci_dev_list_req: the count, and from byte 4 a struct hci_dev_req of 8 bytes for each adapter.
        info = bytearray(struct.pack("=H", struct.unpack_from("=H", listed, 4 + 8 * n)[0]) + bytes(90))
        try:
            ask(HCI_GET_DEVICE_INFO, info)
        except OSError:
            continue
        found.append(device_info(bytes(info)))
    return found


def record(kind, body):
    return MAGIC + kind + struct.pack(">H", len(body)) + body


def b64url(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


class Bt:
    def __init__(self):
        simulate = os.environ.get("AAMIO_BT_SIMULATE", "").strip()
        self.port = int(simulate) if simulate else None
        self.channel = int(os.environ.get("AAMIO_BT_CHANNEL", CHANNEL))
        self.peers = self.peers_of(os.environ.get("AAMIO_BT_PEERS", ""))
        self.out = threading.Lock()
        self.guard = threading.Lock()
        self.links = {}
        self.open_connections = 0
        self.stopping = False
        self.sends_read = 0
        self.server = None
        self.me = ""
        self.takes = None   # whether the adapter takes new connections, as last looked at; None before the first look

    # ---------------------------------------------------------------- addresses

    def own_address(self, named):
        """This machine's address: the one its socket names, or where that is nobody's, as on Linux, the first adapter's
        that is up; "" while none is known, so ready names no address rather than a wrong one."""
        named = (named or "").upper()
        if ADDRESS.fullmatch(named) and named != NOBODY:
            return named
        return next((address for address, up, _ in adapters() or [] if up and address != NOBODY), "")

    def device_of(self, text):
        """A device as this transport names it, or None: a Bluetooth address in capitals, or 127.0.0.1:PORT simulated."""
        text = (text or "").strip()
        if self.port is not None:
            return text if SIMULATED.fullmatch(text) else None
        return text.upper() if ADDRESS.fullmatch(text) else None

    def peers_of(self, text):
        found = []
        for part in (text or "").split(","):
            if not part.strip():
                continue
            device = self.device_of(part)
            if device is None:
                note("%r is no Bluetooth address, as XX:XX:XX:XX:XX:XX, and is left out" % part.strip())
            elif device not in found:
                found.append(device)
        return found

    def where(self, device):
        """The socket address of a device: its Bluetooth address and the channel, or 127.0.0.1 and a port simulated."""
        if self.port is not None:
            host, _, port = device.rpartition(":")
            return host, int(port)
        return device, self.channel

    def new_socket(self):
        if self.port is not None:
            return socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        return socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)

    # ---------------------------------------------------------------- the channel

    def _open(self):
        if self.port is None and not hasattr(socket, "AF_BLUETOOTH"):
            raise OSError("this Python has no Bluetooth sockets: it needs Python on Windows or Linux")
        sock = self.new_socket()
        try:
            if self.port is not None and os.name != "nt":
                # Simulated, a transport started again binds its port while the last one's connections wait out their
                # close. Windows lets it as it is, and there the option would let another program take the port.
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", self.port) if self.port is not None else (socket.BDADDR_ANY, self.channel))
            sock.listen(4)
        except OSError:
            sock.close()
            raise
        name = sock.getsockname()
        self.me = "127.0.0.1:%d" % name[1] if self.port is not None else self.own_address(str(name[0]))
        if not self.me:
            note("this machine's own Bluetooth address could not be read, so ready names none until it can, and a "
                 "partner binds this machine by the address bluetoothctl show gives here")
        return sock

    def hear(self):
        """Open the channel, say ready, and take connections; while it cannot be opened, say down once and try again."""
        said_down = False
        while not self.stopping:
            try:
                sock = self._open()
            except OSError as error:
                if not said_down:
                    what = "port %s" % self.port if self.port is not None else "channel %d" % self.channel
                    self.say({"t": "status", "state": "down", "reason": "Bluetooth %s could not be opened, as when Bluetooth is off: %s" % (what, error)})
                    said_down = True
                time.sleep(RETRY_SECONDS)
                continue
            self.server = sock
            if said_down:
                self.say({"t": "status", "state": "up", "reason": "Bluetooth is open" + (" as %s" % self.me if self.me else "")})
            self.say_ready()
            if self.port is None:
                threading.Thread(target=self.watch, daemon=True).start()
            self.take()
            return

    def watch(self):
        """A look at the adapter every WATCH_SECONDS while the transport runs, and none where the kernel cannot be asked."""
        while not self.stopping and self.look():
            time.sleep(WATCH_SECONDS)

    def look(self):
        """This machine's address once an adapter has one, said in a new ready, and a word when the adapter stops or
        starts taking new connections. False where the kernel cannot be asked."""
        found = adapters()
        if found is None:
            return False
        up = [(address, takes) for address, is_up, takes in found if is_up and address != NOBODY]
        if not up:
            return True
        address, takes = next((adapter for adapter in up if adapter[0] == self.me), up[0])
        if not self.me:
            self.me = address
            self.say_ready()
        if takes != self.takes:
            if not takes:
                self.say({"t": "status", "state": "up", "reason": NOT_TAKEN % address})
            elif self.takes is not None:
                self.say({"t": "status", "state": "up", "reason": TAKEN_AGAIN % address})
            self.takes = takes
        return True

    def take(self):
        while True:
            try:
                conn, peer = self.server.accept()
            except OSError as error:
                if self.stopping:
                    return
                # A transport that can no longer hear says so (B3), rather than go quiet as if nobody were near.
                self.say({"t": "status", "state": "down", "reason": "Bluetooth can no longer be heard: %s" % error})
                return
            with self.guard:
                full = self.open_connections >= CONNECTIONS_MOST
                if not full:
                    self.open_connections += 1
            if full:
                note("a connection from %s was closed: %d are open already" % (peer[0], CONNECTIONS_MOST))
                conn.close()
                continue
            # Over Bluetooth the other machine is the address the connection came from. Simulated, a connection comes
            # from a port of its own, so the machine names the port it listens on in its first record.
            device = None if self.port is not None else self.device_of(str(peer[0]))
            threading.Thread(target=self.read, args=(conn, device, True), daemon=True).start()

    def keep(self, device, conn):
        with self.guard:
            if device not in self.links:
                self.links[device] = conn

    def forget(self, device, conn):
        with self.guard:
            if device is not None and self.links.get(device) is conn:
                del self.links[device]

    def read(self, conn, device, counted=False):
        """Records from one connection until it ends. One of another kind ends the connection: it is not this transport's.
        A connection another machine opened is counted against CONNECTIONS_MOST until it ends."""
        if device is not None:
            self.keep(device, conn)
        buffer = b""
        # Only a connection another machine opened is held to the deadlines: one this side opened is its own.
        introduced = not counted
        opened = time.monotonic()
        record_began = None
        try:
            while not self.stopping:
                if counted:
                    # select and not a timeout on the socket, which would apply to sending over it too.
                    waiting, _, _ = select.select([conn], [], [], POLL_SECONDS)
                    if not waiting:
                        now = time.monotonic()
                        if not introduced and now - opened > INTRO_SECONDS:
                            raise ValueError("it said which machine it is in no %d seconds" % INTRO_SECONDS)
                        if record_began is not None and now - record_began > RECORD_SECONDS:
                            raise ValueError("a record did not come whole within %d seconds" % RECORD_SECONDS)
                        continue
                chunk = conn.recv(65536)
                if not chunk:
                    break
                if not buffer:
                    record_began = time.monotonic()
                buffer += chunk
                while len(buffer) >= 6:
                    kind, length = buffer[3:4], struct.unpack(">H", buffer[4:6])[0]
                    if buffer[:3] != MAGIC or kind not in (b"H", b"F") or length > MAX_FRAME:
                        raise ValueError("not a record of aamio-bt")
                    if len(buffer) < 6 + length:
                        break
                    body, buffer = buffer[6:6 + length], buffer[6 + length:]
                    record_began = time.monotonic() if buffer else None
                    if kind == b"H":
                        introduced = True
                        named = self.device_of(body.decode("ascii", "replace"))
                        if device is None and named is not None:
                            device = named
                            self.keep(device, conn)
                    elif device is not None and len(body) >= 10:
                        self.say({"t": "received", "from": "bt:" + device, "frame": b64url(body)})
        except (OSError, ValueError) as error:
            if not self.stopping:
                note("a connection from %s ended: %s" % (device or "a machine not yet named", error))
        finally:
            self.forget(device, conn)
            if counted:
                with self.guard:
                    self.open_connections -= 1
            try:
                conn.close()
            except OSError:
                pass

    # ---------------------------------------------------------------- sending

    def link(self, device):
        """The connection to a device: the one there is, or a new one, tried twice."""
        with self.guard:
            conn = self.links.get(device)
        if conn is not None:
            return conn, False
        failure = None
        for _ in range(CONNECT_TRIES):
            sock = self.new_socket()
            sock.settimeout(CONNECT_SECONDS)
            try:
                sock.connect(self.where(device))
                sock.settimeout(None)
                sock.sendall(record(b"H", self.me.encode("ascii")))
            except OSError as error:
                failure = error
                sock.close()
                continue
            threading.Thread(target=self.read, args=(sock, device), daemon=True).start()
            return sock, True
        raise failure or OSError("no connection")

    def give(self, device, frame):
        """The frame to one device, over the connection there is, or over a new one when that one has broken."""
        conn, new = self.link(device)
        try:
            conn.sendall(record(b"F", frame))
        except OSError:
            self.forget(device, conn)
            if new:
                raise
            conn, _ = self.link(device)
            conn.sendall(record(b"F", frame))

    def send(self, message):
        frame = base64.urlsafe_b64decode(message["frame"] + "=" * (-len(message["frame"]) % 4))
        if self.server is None:
            return {"t": "error", "id": message["id"], "code": "down", "message": "Bluetooth is not open"}
        if len(frame) > MAX_FRAME:
            return {"t": "error", "id": message["id"], "code": "too_large", "message": "the frame is larger than %d bytes" % MAX_FRAME}
        to = message.get("to")
        if to is None:
            devices = list(self.peers)
            if not devices:
                return {"t": "error", "id": message["id"], "code": "nowhere",
                        "message": "Bluetooth has no broadcast, and AAMIO_BT_PEERS names no machine: a frame to nobody in particular has nowhere to go"}
        else:
            device = self.device_of(to[3:]) if isinstance(to, str) and to.startswith("bt:") else None
            if device is None:
                return {"t": "error", "id": message["id"], "code": "bad_address", "message": "an address is bt:XX:XX:XX:XX:XX:XX"}
            devices = [device]
        sent, reasons = 0, []
        for device in devices:
            try:
                self.give(device, frame)
                sent += 1
            except OSError as error:
                reasons.append("%s: %s" % (device, error))
                note("a frame to %s did not go: %s" % (device, error))
        if sent == 0:
            return {"t": "error", "id": message["id"], "code": "send_failed",
                    "message": "no machine could be reached over Bluetooth (%s): it may be off, too far away, or not answering until its Bluetooth settings are opened" % "; ".join(reasons)}
        return {"t": "sent", "id": message["id"]}

    # ---------------------------------------------------------------- the protocol

    def ready(self):
        """Room, and once the channel is open, where this machine is reached (contract 3, B3)."""
        said = {"t": "ready", "credit": CREDIT, "sends_read": self.sends_read}
        if self.server is not None and self.me:
            said["here"] = ["bt:" + self.me]
        return said

    def say(self, message):
        with self.out:
            self.write(message)

    def say_ready(self):
        # Worked out under the lock that orders the lines. The channel opens, and an address is learned, on threads of
        # their own while the main loop reads sends, and a ready worked out before a send was read and written after
        # that send's ready would say fewer sends read than the one before, which the core refuses.
        with self.out:
            self.write(self.ready())

    def write(self, message):
        sys.stdout.write(json.dumps(message, separators=(",", ":")) + "\n")
        sys.stdout.flush()

    def run(self):
        for line in sys.stdin:
            message = json.loads(line)
            kind = message.get("t")
            if kind == "hello":
                self.say({"t": "describe", "name": NAME, "version": VERSION, "aamio_addon": 3, "medium": "bt",
                          "properties": {"max_frame_up": MAX_FRAME, "max_frame_down": MAX_FRAME, "rate_up": RATE, "rate_down": RATE,
                                         "direction": "duplex", "addressing": "device", "link_ack": False, "airtime": None,
                                         "metadata_visible_to": "range", "medium_encrypts": False}})
                if not message.get("probe"):
                    threading.Thread(target=self.hear, daemon=True).start()
            elif kind == "send":
                self.sends_read += 1
                self.say(self.send(message))
                self.say_ready()
            elif kind == "cancel":
                pass  # a frame is answered before the next line is read, so nothing is left to cancel
            elif kind == "stop":
                break
        self.stopping = True
        with self.guard:
            links = list(self.links.values())
        for conn in links + ([self.server] if self.server is not None else []):
            try:
                conn.close()
            except OSError:
                pass


def main():
    # UTF-8, as contract 3 asks, whatever code page a pipe gets on Windows.
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    try:
        bt = Bt()
    except ValueError as error:
        note("AAMIO_BT_CHANNEL or AAMIO_BT_SIMULATE is not a number: %s" % error)
        sys.exit(1)
    bt.run()


if __name__ == "__main__":
    main()

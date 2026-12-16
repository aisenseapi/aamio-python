"""A two-port loopback transport. The core owns the keys, envelopes and receipts."""

import base64
import json
import os
import select
import socket
import sys
import threading
import time

from . import NAME, __version__

LOCAL = "127.0.0.1"
MAGIC = b"LD1"
MAX_FRAME = 1200
MAX_LINE = 262_144
REOPEN_SECONDS = 0.25
PROPERTIES = {
    "max_frame_up": MAX_FRAME, "max_frame_down": MAX_FRAME,
    "rate_up": 1_000_000, "rate_down": 1_000_000,
    "direction": "duplex", "addressing": "device", "link_ack": False,
    "airtime": None, "metadata_visible_to": "local", "medium_encrypts": False,
}


def port_of(text):
    if not (1 <= len(text) <= 5 and text.isascii() and text.isdigit() and 1024 <= int(text) <= 65535):
        raise ValueError("invalid port")
    return int(text)


def encode(frame):
    return base64.urlsafe_b64encode(frame).rstrip(b"=").decode("ascii")


def read_line():
    line = sys.stdin.buffer.readline(MAX_LINE + 1)
    if not line:
        return {"t": "stop"}
    if not line.endswith(b"\n"):
        raise ValueError("long or incomplete line")
    data = json.loads(line.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("expected an object")
    return data


def say(message):
    sys.stdout.buffer.write((json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8"))
    sys.stdout.buffer.flush()


class LoopDemo:
    def __init__(self):
        self.port = port_of(os.getenv("AAMIO_LOOPDEMO_PORT", "48101"))
        peer = port_of(os.getenv("AAMIO_LOOPDEMO_PEER", "48102"))
        if self.port == peer:
            raise ValueError("the two ports must differ")
        self.peer = (LOCAL, peer)
        self.address = f"{NAME}:{peer}"
        self.sends_read = 0
        self.sock = None
        self.stopping = threading.Event()
        # Keep socket changes, sends_read and all lines to the host in the same order.
        self.lock = threading.Lock()

    def ready(self):
        say({"t": "ready", "credit": 1, "sends_read": self.sends_read, "here": [f"{NAME}:{self.port}"]})

    def hear(self):
        """Only this thread opens or closes the port. Report each outage just once."""
        down = False
        while not self.stopping.is_set():
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    sock.bind((LOCAL, self.port))
                    sock.setblocking(False)
                    with self.lock:
                        self.sock = sock
                        down = False
                        say({"t": "status", "state": "up", "reason": "loopback port open"})
                        self.ready()
                    try:
                        self.listen(sock)
                    finally:
                        with self.lock:
                            self.sock = None
            except OSError:
                if not down:
                    with self.lock:
                        say({"t": "status", "state": "down", "reason": "loopback port unavailable"})
                    down = True
                self.stopping.wait(REOPEN_SECONDS)

    def listen(self, sock):
        while not self.stopping.is_set():
            if not select.select([sock], [], [], 0.1)[0]:
                continue
            try:
                packet, source = sock.recvfrom(65_535)
            except (BlockingIOError, ConnectionResetError):
                # Windows can report an absent peer on the next receive.
                continue
            if source != self.peer or not packet.startswith(MAGIC):
                continue
            frame = packet[len(MAGIC):]
            if 1 <= len(frame) <= MAX_FRAME:
                with self.lock:
                    say({"t": "received", "from": self.address, "frame": encode(frame)})

    def send(self, message, started):
        """One nonblocking write. There is no queued frame for a later cancel."""
        frame_id = message.get("id")
        if not isinstance(frame_id, str) or len(frame_id) > 64:
            raise ValueError("invalid frame id")

        def error(code, reason):
            return {"t": "error", "id": frame_id, "code": code, "message": reason}

        if self.sock is None:
            return error("down", "the port is closed")
        if "to" not in message or message["to"] not in (None, self.address):
            return error("bad_address", "use the configured loopback peer")
        text = message.get("frame")
        if not isinstance(text, str) or not text:
            return error("bad_frame", "missing frame")
        if len(text) > (MAX_FRAME * 4 + 2) // 3:
            return error("too_large", "frame exceeds the port limit")
        try:
            frame = base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)
        except ValueError:
            return error("bad_frame", "invalid base64url")
        if encode(frame) != text:
            return error("bad_frame", "use unpadded base64url")
        deadline = message.get("deadline_ms")
        if type(deadline) is not int or (time.monotonic() - started) * 1000 >= deadline:
            return error("deadline", "no time left to send")
        try:
            self.sock.sendto(MAGIC + frame, self.peer)
        except OSError:
            return error("send_failed", "the local socket refused the frame")
        return {"t": "sent", "id": frame_id}

    def run(self):
        reader = threading.Thread(target=self.hear)
        reader.start()
        try:
            while True:
                message = read_line()
                if message.get("t") == "stop":
                    break
                if message.get("t") == "cancel":
                    continue
                if message.get("t") != "send":
                    raise ValueError("unexpected message")
                started = time.monotonic()
                with self.lock:
                    self.sends_read += 1  # Every send counts, even one refused during an outage.
                    say(self.send(message, started))
                    if self.sock is not None:
                        self.ready()
        finally:
            self.stopping.set()
            reader.join()


def main():
    try:
        hello = read_line()
        if hello.get("t") == "stop":
            return 0
        version = hello.get("aamio_addon")
        if (hello.get("t") != "hello" or type(version) is not int or version != 3
                or type(hello.get("probe", False)) is not bool):
            raise ValueError("expected hello")
        say({"t": "describe", "name": NAME, "version": __version__, "aamio_addon": 3,
             "medium": NAME, "properties": PROPERTIES})
        if hello.get("probe"):
            # A probe must work without a configured device.
            if read_line().get("t") != "stop":
                raise ValueError("expected stop after probe")
        else:
            try:
                transport = LoopDemo()
            except ValueError:
                print("loopdemo: set two distinct ports from 1024 to 65535", file=sys.stderr)
                return 1
            transport.run()
    except (ValueError, RecursionError):
        print("loopdemo: invalid contract 3 input", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

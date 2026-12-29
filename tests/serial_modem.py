"""A modem and a wire for the tests of addons/serial.

The modem accepts either legacy TX or tagged TXID with an echoed attempt ID. The transport reaches it through a
pyserial URL, socket://127.0.0.1:PORT. Two of them joined are an air between
two homes: what one is given with TX, the other says with RX. It can also answer wrongly, late or not at all, say lines
of its own, and go away and come back, as a port that leaves USB does.

The wire carries bytes as they are between its two ends, for two transports that speak straight to each other.
"""

import base64
import os
import re
import socket
import threading
import time


def b64url(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def unb64url(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hang_up(*parts):
    """Close sockets that a thread of ours may be waiting on. Linux keeps a connection, and a port that is listened to,
    until that wait is over, so they are shut down first. Then the other side sees it at once, as it does on Windows."""
    for part in parts:
        if part is not None:
            try:
                part.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            part.close()


class Modem:
    def __init__(self, answers="ok", listening=True, port=0, tagged=False):
        self.tagged = tagged
        self.answers = answers          # ok, err, silent, talk_then_err, or hold: TXOK only once release is set
        self.release = threading.Event()
        self.other = None               # the modem at the other end of the air, if any
        self.taken = []                 # the frames it was given with TX, in order
        self.lines = []                 # every line it read
        self.connections = 0
        self.lock = threading.Lock()
        self.connection = None
        self.closed = False
        self.server = None
        self.port = port
        if listening:
            self.listen()

    @property
    def url(self):
        return "socket://127.0.0.1:%d" % self.port

    def listen(self):
        """Open the port, the same one as before when there was one: the modem is there, or there again."""
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if os.name != "nt":
            # The same port again right after it was closed, which Windows gives without being asked.
            server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", self.port))
        server.listen(4)
        self.port = server.getsockname()[1]
        self.server = server
        threading.Thread(target=self._accept, args=(server,), daemon=True).start()

    def join(self, other):
        self.other, other.other = other, self

    def _accept(self, server):
        while not self.closed:
            try:
                connection, _ = server.accept()
            except OSError:
                return
            with self.lock:
                self.connection = connection
                self.connections += 1
            threading.Thread(target=self._serve, args=(connection,), daemon=True).start()

    def _serve(self, connection):
        buffer = b""
        while True:
            try:
                data = connection.recv(65_536)
            except OSError:
                return
            if not data:
                return
            buffer += data
            while b"\n" in buffer:
                raw, buffer = buffer.split(b"\n", 1)
                self._line(connection, raw.decode("ascii", "replace").strip())

    def _line(self, connection, text):
        self.lines.append(text)
        if self.tagged:
            parts = re.fullmatch(r"TXID ([0-9a-f]{32}) ([A-Za-z0-9_-]+)", text)
            if not parts:
                return
            tag, encoded = parts.groups()
        else:
            if not text.startswith("TX "):
                return
            tag, encoded = None, text[3:]
        frame = unb64url(encoded)
        self.taken.append(frame)
        if self.answers == "silent":
            return
        if self.answers == "hold":
            threading.Thread(target=self._after_release, args=(connection, frame, tag), daemon=True).start()
            return
        if self.answers == "talk_then_err":
            self._write(connection, "TXOKAY heard 12")
        if self.answers in ("err", "talk_then_err"):
            self._write(connection, ("TXERRID " + tag if tag else "TXERR") + " channel busy")
            return
        self._sent(connection, frame, tag)

    def _after_release(self, connection, frame, tag):
        """A frame held back is sent in the end, whatever the modem answers to the frames after it."""
        self.release.wait(60)
        self._sent(connection, frame, tag)

    def _sent(self, connection, frame, tag):
        self._write(connection, ("TXOKID " + tag if tag else "TXOK") + " %d 12" % len(frame))
        if self.other is not None:
            self.other.hear(frame)

    def _write(self, connection, line):
        try:
            connection.sendall((line + "\r\n").encode("ascii"))
        except OSError:
            pass

    def say(self, line):
        """A line from the modem to whoever is connected now."""
        with self.lock:
            connection = self.connection
        if connection is not None:
            self._write(connection, line)

    def hear(self, frame, extra="-71 9.5"):
        """The modem heard a frame on its medium."""
        self.say("RX %s %s" % (b64url(frame), extra))

    def connected(self, seconds=15, count=1):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            with self.lock:
                if self.connection is not None and self.connections >= count:
                    return True
            time.sleep(0.05)
        return False

    def wait_for_frames(self, count, seconds=10):
        """The frames actually read off the wire, including any that came too early."""
        until = time.monotonic() + seconds
        while len(self.taken) < count and time.monotonic() < until:
            time.sleep(0.02)
        return list(self.taken)

    def go_away(self):
        """The port leaves: the connection is cut and nobody listens until listen is called again."""
        with self.lock:
            connection, self.connection = self.connection, None
        server, self.server = self.server, None
        hang_up(connection, server)

    def close(self):
        self.closed = True
        self.release.set()
        self.go_away()


class End:
    """One end of a wire: the port on 127.0.0.1 a transport reaches it through, and what came in at it."""

    def __init__(self, wire, index):
        self.wire, self.index = wire, index
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(2)
        self.port = self.server.getsockname()[1]
        self.connection = None
        self.given = b""                # every byte written into this end
        threading.Thread(target=self._accept, daemon=True).start()

    @property
    def url(self):
        return "socket://127.0.0.1:%d" % self.port

    @property
    def lines(self):
        return [line.strip() for line in self.given.decode("ascii", "replace").split("\n") if line.strip()]

    def _accept(self):
        while not self.wire.closed:
            try:
                connection, _ = self.server.accept()
            except OSError:
                return
            self.connection = connection
            threading.Thread(target=self._pump, args=(connection,), daemon=True).start()

    def _pump(self, connection):
        while True:
            try:
                data = connection.recv(65_536)
            except OSError:
                return
            if not data:
                return
            self.given += data
            self.wire.carry(self.index, data)

    def write(self, data):
        connection = self.connection
        if connection is not None:
            try:
                connection.sendall(data)
            except OSError:
                pass

    def close(self):
        hang_up(self.connection, self.server)


class Wire:
    """A line that carries bytes as they are between its two ends, as a cable between two serial ports does, or a pair of
    radio modules that pass on what they are given. With echo, each end also gets back what it wrote itself."""

    def __init__(self, echo=False):
        self.closed = False
        self.echo = echo
        self.ends = (End(self, 0), End(self, 1))

    def carry(self, index, data):
        self.ends[1 - index].write(data)
        if self.echo:
            self.ends[index].write(data)

    def close(self):
        self.closed = True
        for end in self.ends:
            end.close()

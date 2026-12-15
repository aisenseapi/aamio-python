"""Adapter for the tagged serial modem wire convention used by aamio-serial."""
from contextlib import ExitStack
import binascii
import os
import time

from aamio.crypto import b64url, unb64url

from .bridge import SIDES

MAX_LINE = 2048


class Modem:
    def __init__(self, bridge, side):
        self.side, self.bridge = side, bridge
        self.generation = bridge.generation
        self.line = bytearray()
        self.skip = False

    def feed(self, chunk):
        if self.generation != self.bridge.generation:
            return  # A buffered line from a retired handle cannot enter a new port session.
        for byte in chunk:
            if byte == 10:
                if not self.skip:
                    self._parse(bytes(self.line))
                self.line.clear()
                self.skip = False
            elif self.skip:
                continue
            elif len(self.line) == MAX_LINE:
                self.line.clear()
                self.skip = True
                self.bridge.stats["line_too_long"] += 1
            else:
                self.line.append(byte)

    def _parse(self, line):
        try:
            words = line.decode("ascii").split()
            if len(words) < 2:
                return
            word, value = words[:2]
            if word in ("TXERRID", "TXOKID"):
                self.bridge.result(self.side, value, word == "TXOKID")
            elif word == "RX":
                frame = unb64url(value)
                if b64url(frame) != value:
                    raise ValueError
                self.bridge.receive(self.side, frame)
        except (UnicodeError, ValueError, binascii.Error):
            self.bridge.stats["bad_line"] += 1

    def outgoing(self):
        if self.generation != self.bridge.generation:
            return None
        attempt = self.bridge.transmit(self.side)
        if attempt is None:
            return None
        token, frame = attempt
        wire = f"TXID {token} {b64url(frame)}\n".encode("ascii")
        # Recheck after formatting. A process can be suspended while preparing this line.
        self.bridge.tick()
        queue = self.bridge.queues[self.side]
        if not queue or queue[0].token != token:
            return None
        return wire


def serve(bridge, left, right, baud=115200, *, open_port=None, report=None):
    """Two explicitly named local ports. Stop on disconnect. No reopen or legacy fall-back."""
    if not left or not right or left.casefold() == right.casefold() or any("://" in p for p in (left, right)):
        raise ValueError("two_distinct_local_ports_required")
    if type(baud) is not int or baud <= 0:
        raise ValueError("bad_baud")
    bridge.tick()
    if bridge.closed:
        return bridge.status()
    # Distinct device names may be two aliases for the same local terminal.
    if os.name == "posix":
        try:
            if os.path.samefile(left, right):
                raise ValueError("two_distinct_local_ports_required")
        except OSError:
            pass  # Let the backend report missing or inaccessible ports.
    if open_port is None:
        try:
            from serial import Serial as open_port
        except ImportError as exc:
            raise ValueError("install_serial_extra") from exc
    with ExitStack() as stack:
        try:
            ports = {}
            for side, name in zip(SIDES, (left, right)):
                bridge.tick()
                if bridge.closed:
                    return bridge.status()
                ports[side] = stack.enter_context(open_port(name, baud, timeout=0, write_timeout=1))
            modems = {s: Modem(bridge, s) for s in SIDES}
            if report:
                report(bridge.status())
                at = bridge.clock() + 10
            while True:
                bridge.tick()
                if bridge.closed:
                    return bridge.status()
                for side, port in ports.items():
                    modem = modems[side]
                    modem.feed(port.read(4096))
                    wire = modem.outgoing()
                    if wire is not None and port.write(wire) != len(wire):
                        raise OSError("short_write")
                if report and not bridge.closed and bridge.clock() >= at:
                    report(bridge.status())
                    at = bridge.clock() + 10
                time.sleep(0.005)
        finally:
            bridge.disconnect()

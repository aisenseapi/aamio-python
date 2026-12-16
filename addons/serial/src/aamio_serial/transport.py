"""serial: a transport under contract 3: frames over a serial port, through a modem or straight to another aamio.

Through a modem. Each line ends with a line feed and each frame is base64url without padding. Legacy modems use:

    TX <frame>        to the modem: send this frame
    TXOK ...          from the modem: the frame was handed to the medium
    TXERR <why>       from the modem: it was not
    RX <frame> ...    from the modem: a frame it heard

What follows TXOK, and the frame of an RX, is the modem's own, as a signal strength. Any other line is the modem's own
talk and goes to the log, also one that begins with the letters of an answer, as TXOKAY: an answer is the whole first
word. The transport gives the modem one frame at a time and waits for its answer before the next.

A legacy modem returns exactly one terminal answer per TX, in order. A TX whose outcome is unknown holds the next
frame until that answer arrives, also across a port that goes away and comes back. The core's state_dir records the
outstanding TX, so a transport that is started again knows an answer is owed: it waits for it as long as the modem has
to answer, and then takes it as lost. The core starts a transport again when it has given no room for a minute and
leaves it down after three such stops, so one that waited for good for an answer the modem never gives would carry
nothing again, in either direction, until somebody removed a file by hand. The README says what this leaves open.
Tagged mode closes it.

Three refusals in a row, TXERR or TXERRID, say the medium does not reach the other end: down is said and no room is
given until the core starts the transport again, with the pauses of a reported outage. A TXOK starts the count again.

In tagged mode, TXID <id> <frame> requests transmission and TXOKID <id> or TXERRID <id> <reason> answers it.
Each attempt has a fresh 32-digit lowercase hex id. RX is unchanged. A timeout or disconnect retires the id.
Only the matching reply can acknowledge an attempt, including after a restart.

Straight to another aamio, with AAMIO_SERIAL_DIRECT. The port is then a line that carries bytes as they are to the same
transport at the other end: a cable between two machines, or a pair of radio modules that pass on what they are given.
No modem answers, so the transport writes "RX <frame>" itself, which the other end reads as a frame heard, and the frame
is sent when it is written and its time at the rate in AAMIO_SERIAL_RATE has passed.

The transport encrypts and checks nothing: the core seals and verifies (contract 3, part A). What the modem and the
medium show to others, it cannot hide: with a radio, anyone in range sees that frames go, how big and when. It counts no
airtime either: a radio's rules for airtime are the modem's and its owner's to keep. A frame that comes back as it was
sent, as an echo on the line, is let go.

A probe, as enable makes before anything is recorded, gets a description and nothing more: no port is opened and no room
is given, and it needs none of the variables below, which a probe is not given (contract 3, B3). A real start reads
them; one it cannot start with ends it with a line that names it.

    AAMIO_SERIAL_PORT       the modem's serial port, as COM8 or /dev/ttyACM0, or a pyserial URL as socket://127.0.0.1:7070
    AAMIO_SERIAL_BAUD       its speed, 115200 if left out
    AAMIO_SERIAL_MAX_FRAME  the largest frame the modem takes, in bytes, 64 if left out, from 10 to 65535
    AAMIO_SERIAL_RATE       bytes a second the medium carries, 200 if left out
    AAMIO_SERIAL_DIRECT     1 when the port is a line straight to another aamio and no modem answers, 0 if left out
    AAMIO_SERIAL_PROTOCOL   legacy (default) or tagged; tagged requires a modem that supports TXID
    AAMIO_SERIAL_ANSWER     seconds the modem has to answer a TX, 12 if left out, from 1 to 25
    AAMIO_SERIAL_LATE       seconds after a TX before a missing answer is reported as link down (default: twice ANSWER)
    AAMIO_SERIAL_LINK_ACK   1 when the modem says TXOK only once the medium confirmed the frame, 0 if left out
    AAMIO_SERIAL_VISIBLE    who sees that frames go: range (a radio, if left out), local (a wire) or operator
    AAMIO_SERIAL_DTR        on or off: the DTR line is set so before the port opens. Left out, the driver decides
    AAMIO_SERIAL_RTS        the same for the RTS line
"""

import base64
import collections
import hashlib
import json
import math
import os
import queue
import secrets
import sys
import threading
import time
from pathlib import Path

NAME, VERSION = "serial", "0.1.4"
CREDIT = 1               # one frame at a time: the modem answers each before the next is given
REFUSED_DOWN = 3         # refusals in a row (TXERR) that say the medium does not reach the other end
BAUD = 115200
MAX_FRAME, RATE = 64, 200.0   # the careful corner: what the smallest and the slowest of the known modems take
ANSWER_SECONDS = 12.0
WRITE_SECONDS = 5        # a line to the modem that is not taken in this time: the port is stuck
REOPEN_SECONDS = 5.0
LINE_MOST = 131_072      # a line from the modem longer than this is no line: an RX of the largest frame is 87 388 bytes
TALK_A_MINUTE = 20       # lines of the modem's own talk that go to the log in a minute; the rest are counted
OWN_SECONDS = 30.0       # a frame heard this long after it was sent, with the same bytes, is its own echo
LINE_SHARE = 0.7         # the share of a line's bytes that are the frame's: base64url, and RX and the line feed around it
VISIBLE = ("range", "local", "operator")
ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


class SettingError(Exception):
    """A setting the transport cannot start with: said on standard error, naming the variable, and it ends with 1."""


def note(text):
    sys.stderr.write("aamio-serial: %s\n" % text)
    sys.stderr.flush()


def b64url(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def unb64url(text):
    """The bytes of base64url without padding, or ValueError: the standard library takes other characters in silence."""
    if not isinstance(text, str) or not text or any(character not in ALPHABET for character in text) or len(text) % 4 == 1:
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def whole_of(env, name, default, lowest, highest, what):
    text = env.get(name, "").strip()
    if not text:
        return default
    try:
        value = int(text)
    except ValueError:
        raise SettingError("%s is %s" % (name, what)) from None
    if not lowest <= value <= highest:
        raise SettingError("%s is %s" % (name, what))
    return value


def number_of(env, name, default, lowest, highest, what):
    text = env.get(name, "").strip()
    if not text:
        return default
    try:
        value = float(text)
    except ValueError:
        raise SettingError("%s is %s" % (name, what)) from None
    if math.isnan(value) or not lowest <= value <= highest:
        raise SettingError("%s is %s" % (name, what))
    return value


def choice_of(env, name, default, choices, what):
    text = env.get(name, "").strip().lower()
    if not text:
        return default
    if text not in choices:
        raise SettingError("%s is %s" % (name, what))
    return choices[text]


class Settings:
    """What a real start runs with, read and checked before the port is opened."""

    def __init__(self, env):
        self.port = env.get("AAMIO_SERIAL_PORT", "").strip()
        if not self.port:
            raise SettingError("AAMIO_SERIAL_PORT is the modem's serial port, as COM8 or /dev/ttyACM0, and it is not set")
        self.baud = whole_of(env, "AAMIO_SERIAL_BAUD", BAUD, 1, 10_000_000, "the port's speed in bits a second, a whole number from 1")
        self.max_frame = whole_of(env, "AAMIO_SERIAL_MAX_FRAME", MAX_FRAME, 10, 65_535,
                                  "the largest frame the modem takes in bytes, a whole number from 10 to 65535")
        self.rate = number_of(env, "AAMIO_SERIAL_RATE", None, 0.001, 1e9, "bytes a second the medium carries, above 0")
        # At most 25: the core waits 30 seconds for a frame's answer.
        self.answer = number_of(env, "AAMIO_SERIAL_ANSWER", ANSWER_SECONDS, 1, 25, "seconds the modem has to answer a TX, from 1 to 25")
        self.late = number_of(env, "AAMIO_SERIAL_LATE", None, 1, 86_400,
                              "seconds after a TX before a missing answer is reported as link down, from 1 to 86400")
        if self.late is not None and self.late <= self.answer:
            raise SettingError("AAMIO_SERIAL_LATE is more than AAMIO_SERIAL_ANSWER: an answer is late only after the time it has")
        self.direct = choice_of(env, "AAMIO_SERIAL_DIRECT", False, {"1": True, "0": False},
                                "1 when the port is a line straight to another aamio and no modem answers, or 0")
        self.protocol = choice_of(env, "AAMIO_SERIAL_PROTOCOL", "legacy", {"legacy": "legacy", "tagged": "tagged"},
                                  "legacy or tagged")
        if self.direct and self.protocol == "tagged":
            raise SettingError("AAMIO_SERIAL_PROTOCOL=tagged needs a modem that answers; turn off AAMIO_SERIAL_DIRECT")
        self.link_ack = choice_of(env, "AAMIO_SERIAL_LINK_ACK", False, {"1": True, "0": False},
                                  "1 when TXOK means the medium confirmed the frame, or 0")
        if self.direct and self.link_ack:
            raise SettingError("AAMIO_SERIAL_LINK_ACK is for a modem that answers, and with AAMIO_SERIAL_DIRECT there is none: set one of them")
        if self.rate is None:
            # Through a modem, the careful corner. Straight, what the port's own speed carries: ten bits a byte, and a
            # frame of n bytes is a line of about 1.37 n, so seven tenths of the line's bytes are the frame's.
            self.rate = self.baud / 10 * LINE_SHARE if self.direct else RATE
        self.visible = choice_of(env, "AAMIO_SERIAL_VISIBLE", "range", {name: name for name in VISIBLE},
                                 "who sees that frames go: range, local or operator")
        lines = {"on": True, "off": False}
        self.dtr = choice_of(env, "AAMIO_SERIAL_DTR", None, lines, "on or off")
        self.rts = choice_of(env, "AAMIO_SERIAL_RTS", None, lines, "on or off")


def open_port(settings, serial):
    """The port, opened. DTR and RTS are set before it opens where the settings say so: the USB serial of some
    boards restarts the chip when they change, and others send nothing until DTR is on."""
    port = serial.serial_for_url(settings.port, settings.baud, timeout=0.5, write_timeout=WRITE_SECONDS, do_not_open=True)
    if settings.dtr is not None:
        port.dtr = settings.dtr
    if settings.rts is not None:
        port.rts = settings.rts
    port.open()
    return port


class Modem:
    def __init__(self):
        self.out = threading.Lock()
        self.settings = None
        self.serial = None
        self.port = None
        self.stopping = False
        self.sends_read = 0
        self.sends = queue.Queue()
        self.answers = queue.Queue()
        self.link = threading.Lock()       # port, outstanding TX and publication of up/down/credit
        self.reported_up = None
        self.reported_reason = None
        # Frames the modem refused in a row with TXERR. At REFUSED_DOWN the medium does not reach the other end, as when
        # the radio link to it is gone while the port is here: down is said and no room is given, so a message waits
        # in the core's queue instead of using its tries in a minute, and the core starts the transport again with the
        # pauses of a reported outage (field round 3, 16 December 2026). A TXOK starts the count again.
        self.refused = 0
        self.refused_down = False
        self.tx_state = "idle"             # idle -> waiting (write attempted) -> answered -> idle (marker removed)
        self.tx_id = None                  # tagged attempt whose terminal reply the reader can still accept
        self.pending_file = None
        self.given_at = 0.0
        self.inherited = False             # the answer owed is to a frame given before this start
        self.opened_at = None              # when the port that is open now was opened
        # Frames given and not answered yet, those of them the core has cancelled, and the one handed to the driver: a
        # cancelled frame is answered cancelled when it was not handed over, and is sent when it was (contract 3, B3.2).
        self.turns = threading.Lock()
        self.pending = set()
        self.cancelled = set()
        self.handed = None
        self.talk = collections.deque()
        self.talk_left_out = 0
        self.not_frames = 0
        self.own = {}                      # SHA-256 of each frame sent of late -> when: what comes back is an echo
        self.echoes = 0

    def say(self, message):
        line = json.dumps(message, separators=(",", ":")) + "\n"
        with self.out:
            sys.stdout.write(line)
            sys.stdout.flush()

    def describe(self):
        """What the medium is: with its own settings once started, with the defaults to a probe, which has none."""
        settings = self.settings
        max_frame = settings.max_frame if settings else MAX_FRAME
        rate = settings.rate if settings else RATE
        return {"t": "describe", "name": NAME, "version": VERSION, "aamio_addon": 3, "medium": "serial",
                "properties": {"max_frame_up": max_frame, "max_frame_down": max_frame, "rate_up": rate, "rate_down": rate,
                               "direction": "half", "addressing": "none", "link_ack": settings.link_ack if settings else False,
                               "airtime": None, "metadata_visible_to": settings.visible if settings else "range",
                               "medium_encrypts": False}}

    def start(self, state_dir):
        """A real start: the settings read and checked, and the port opened by the thread that reads it."""
        self.settings = Settings(os.environ)
        try:
            import serial  # pyserial
        except ImportError:
            raise SettingError("pyserial is not installed in this Python: pip install pyserial") from None
        self.serial = serial
        if state_dir and not self.settings.direct and self.settings.protocol == "legacy":
            port_id = hashlib.sha256(self.settings.port.encode("utf-8")).hexdigest()
            self.pending_file = Path(state_dir) / ("serial-pending-" + port_id)
            if self.pending_file.exists():
                self.tx_state = "waiting"
                self.inherited = True
                self.given_at = time.monotonic()

    # ---------------------------------------------------------------- the modem

    def status(self, up, reason):
        """With self.link held, say that the link went up or down, and a new reason for being down: what was said last
        is then why it is down now, also when the port is back and an answer is still owed."""
        if self.reported_up != up or (not up and reason != self.reported_reason):
            self.say({"t": "status", "state": "up" if up else "down", "reason": reason})
            self.reported_up, self.reported_reason = up, reason

    def ready(self):
        """With self.link held, publish credit only for a connected port with no outstanding reply, and none while the
        modem refuses every frame: a start of the transport tries the medium again."""
        if self.refused_down:
            return
        if self.port is not None and self.tx_state == "idle" and not self.stopping:
            reason = "a line on %s straight to another aamio" if self.settings.direct else "a modem on %s"
            self.status(True, reason % self.settings.port)
            with self.turns:
                if not self.pending:
                    self.say({"t": "ready", "credit": CREDIT, "sends_read": self.sends_read})

    def _take_port(self, port):
        """With self.link held, hand this handle to exactly one closer, never a later open."""
        if self.port is port:
            self.port = None
            self.opened_at = None
            return port
        return None

    @staticmethod
    def _close_port(port):
        # Driver cleanup can wake the reader or a blocked write. Never hold self.link here.
        if port is not None:
            try:
                port.close()
            except (OSError, ValueError):
                pass

    def hear(self):
        """Open the port and read its lines. While it cannot be opened, say down once and try again."""
        while not self.stopping:
            try:
                port = open_port(self.settings, self.serial)
            except (OSError, ValueError) as error:
                with self.link:
                    self.status(False, "the port %s does not open: %s. Tried again every %d seconds"
                                % (self.settings.port, error, REOPEN_SECONDS))
                self.sleep(REOPEN_SECONDS)
                continue
            with self.link:
                self.port = port
                self.opened_at = time.monotonic()
                if self.tx_state != "idle" and self.inherited:
                    self.status(False, "the port %s is open, and the answer to a frame given before this start is owed: it "
                                "has %g seconds to come and is then taken as lost" % (self.settings.port, self.settings.answer))
                elif self.tx_state != "idle" and self.settings.protocol == "legacy":
                    self.status(False, "the port %s is open, and the answer to the frame given last is still owed: no frame "
                                "is given until it has come" % self.settings.port)
                else:
                    self.ready()
            why = self.read(port)
            with self.link:
                closing = self._take_port(port)
                if not self.stopping:
                    self.status(False, "the port %s went away: %s" % (self.settings.port, why))
                    if self.tx_state == "waiting":
                        self.tx_id = None
                        self.answers.put(None)
            self._close_port(closing)
            if self.stopping:
                return
            self.sleep(1.0)

    def sleep(self, seconds):
        """So long and no longer, in pieces short enough that a stop is not waited on."""
        until = time.monotonic() + seconds
        while not self.stopping:
            left = until - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(left, 0.1))

    def read(self, port):
        """The lines that come in, until the port fails or the transport stops: why it ended."""
        buffer = b""
        try:
            while not self.stopping:
                # One byte or the timeout, then what has come with it: a read of many bytes waits out the timeout
                # for every line, and each answer then comes half a second late.
                data = port.read(1)
                if data:
                    data += port.read(port.in_waiting)
                elif not getattr(port, "is_open", True):
                    return "the port was closed"
                buffer += data
                while b"\n" in buffer:
                    raw, buffer = buffer.split(b"\n", 1)
                    self.line(raw.decode("ascii", "replace").strip())
                if len(buffer) > LINE_MOST:
                    buffer = b""
                    self.said("more than %d bytes without the end of a line: let go" % LINE_MOST)
        except (OSError, ValueError, TypeError, AttributeError) as error:
            return "%s: %s" % (error.__class__.__name__, error)
        return "stopped"

    def line(self, text):
        # The whole first word says what a line is. TXOKAY is the modem's own talk, and was taken for TXOK.
        word = text.split(None, 1)[0] if text else ""
        if word == "RX":
            parts = text.split()[1:]
            try:
                frame = unb64url(parts[0]) if parts else b""
            except ValueError:
                frame = b""
            # A frame as contract 3 makes them: at least ten bytes, AF first, and no larger than the medium takes.
            if 10 <= len(frame) <= self.settings.max_frame and frame[:2] == b"AF":
                if self.is_own(frame):
                    self.echoes += 1
                    if self.echoes == 1:
                        note("a frame came back with the bytes it was sent with: the line echoes, and echoes are let go")
                else:
                    self.say({"t": "received", "from": None, "frame": b64url(frame)})
            else:
                self.not_frames += 1
                if self.not_frames in (1, 10, 100) or self.not_frames % 1000 == 0:
                    note("%d RX line(s) so far did not hold a frame of 10 to %d bytes that begins with AF: let go"
                         % (self.not_frames, self.settings.max_frame))
        elif word in ("TXOK", "TXERR", "TXOKID", "TXERRID"):
            with self.link:
                if self.tx_state == "waiting":
                    if self.settings.protocol == "tagged":
                        parts = text.split(None, 2)
                        if word in ("TXOKID", "TXERRID") and len(parts) >= 2 and parts[1] == self.tx_id:
                            self.tx_id = None  # consume the id before a duplicate can enter the queue
                            self.answers.put(text)
                            return
                    elif word in ("TXOK", "TXERR"):
                        self.answers.put(text)
                        return
            self.said("an answer nobody waited for: %s" % text[:120])
        elif text:
            self.said("modem: " + text[:200])

    def said(self, text):
        """The modem's own talk, to the log: at most TALK_A_MINUTE lines a minute, and the rest counted and said once."""
        now = time.monotonic()
        while self.talk and now - self.talk[0] > 60:
            self.talk.popleft()
        if len(self.talk) >= TALK_A_MINUTE:
            self.talk_left_out += 1
            return
        if self.talk_left_out:
            note("%d more line(s) from the modem were left out of the log" % self.talk_left_out)
            self.talk_left_out = 0
        self.talk.append(now)
        note(text)

    # ---------------------------------------------------------------- the frames

    def hand_over(self, frame_id, frame):
        """The last step before the driver is given the frame. A cancel the core gave before it holds the frame back:
        False, and nothing is kept of it. Otherwise the frame is marked as handed over, so a cancel that comes after
        is too late, and its bytes are kept to know its echo by. Nothing that can wait stands between this and the
        write, so a cancel in between comes as the frame is sent, and sent is what holds (contract 3, B3.2)."""
        now = time.monotonic()
        with self.turns:
            if frame_id in self.cancelled:
                return False
            self.handed = frame_id
            for digest in [digest for digest, at in self.own.items() if now - at > OWN_SECONDS]:
                del self.own[digest]
            self.own[hashlib.sha256(frame).digest()] = now
            return True

    def is_own(self, frame):
        with self.turns:
            at = self.own.get(hashlib.sha256(frame).digest())
        return at is not None and time.monotonic() - at <= OWN_SECONDS

    def given(self, frame_id):
        with self.turns:
            self.sends_read += 1
            self.pending.add(frame_id)

    def cancel(self, frame_id):
        """The core cancelled a frame. One handed to the driver already, and one answered already, are ignored, as
        contract 3 says, and not kept. It never waits for the driver, so a stop that comes next is read at once."""
        with self.turns:
            if frame_id in self.pending and frame_id != self.handed:
                self.cancelled.add(frame_id)

    def was_cancelled(self, frame_id):
        with self.turns:
            return frame_id in self.cancelled

    def done_with(self, frame_id):
        """A frame answered: nothing of it is kept, so the core can give the same id again."""
        with self.turns:
            self.pending.discard(frame_id)
            self.cancelled.discard(frame_id)
            self.handed = None

    def speak(self):
        """Give the modem what the core gives, one frame at a time, each when the one before is answered."""
        if self.tx_state == "waiting":  # the previous process left a TX outstanding
            self.settle()
            with self.link:
                self.ready()
        while not self.stopping:
            try:
                message = self.sends.get(timeout=0.2)
            except queue.Empty:
                continue
            frame_id = message.get("id")
            self.say(self.send(frame_id, message))
            if self.tx_state != "idle":
                self.settle()
            self.done_with(frame_id)
            # Room for the next only now: the frame is answered, and no answer of the modem's is owed.
            with self.link:
                self.ready()

    def retire_answer(self):
        """A terminal reply is known. Clear its marker before granting the next credit."""
        with self.link:
            self.tx_state = "answered"
            if self.pending_file is not None:
                try:
                    self.pending_file.unlink(missing_ok=True)
                except OSError as error:
                    self.status(False, "could not clear the pending TX in %s: %s" % (self.pending_file, error))
                    return
            self.tx_state = "idle"

    def settle(self):
        """Retire a legacy TX only after its terminal reply, also across a port that went away and came back. An answer
        owed from before this start has the time the modem has to answer, and is then taken as lost."""
        threshold = self.settings.late or 2 * self.settings.answer
        said_down = False
        while self.tx_state == "waiting" and not self.stopping:
            if self.inherited:
                # Counted on a port that is open in this process: an answer can come on no other. Without this end, an
                # answer the modem never gives stops the transport for good. The core starts a transport again when it
                # has given no room for a minute, and that start would find the file and wait again, every time.
                with self.link:
                    opened_at = self.opened_at
                if opened_at is not None and time.monotonic() - opened_at >= self.settings.answer:
                    note("the answer to a frame given before this start has not come in the %g seconds the modem has: "
                         "taken as lost, and frames are given again" % self.settings.answer)
                    self.retire_answer()
                    break
            waited = time.monotonic() - self.given_at
            if not self.inherited and not said_down and waited >= threshold:
                with self.link:
                    self.status(False, "the modem has not answered a frame given at least %g seconds ago; "
                                "its answers do not say which frame they are for" % threshold)
                said_down = True
            try:
                late = self.answers.get(timeout=0.2)
            except queue.Empty:
                continue
            if late is None:
                # A closed port can be reopened while the same modem still holds the reply.
                continue
            self.retire_answer()
            if self.inherited:
                note("the answer to a frame given before this start came: %s" % late[:120])
            else:
                note("the modem answered after the %g seconds it has: %s" % (self.settings.answer, late[:120]))
        while self.tx_state == "answered" and not self.stopping:
            self.sleep(1.0)
            self.retire_answer()
        if self.tx_state == "idle":
            self.inherited = False

    def send(self, frame_id, message):
        """Give one frame to the modem. A legacy write with no terminal reply keeps the slot outstanding."""
        def failed(code, text):
            return {"t": "error", "id": frame_id, "code": code, "message": text}

        try:
            frame = unb64url(message.get("frame"))
        except ValueError:
            return failed("bad_frame", "the frame is not base64url")
        if len(frame) > self.settings.max_frame:
            return failed("too_large", "a frame is at most %d bytes here, as AAMIO_SERIAL_MAX_FRAME says" % self.settings.max_frame)
        # The medium has no addresses: whatever to says, the frame goes to everyone the modem reaches.
        if self.was_cancelled(frame_id):
            return failed("cancelled", "cancelled before it was given to the modem: nothing was sent")
        direct = self.settings.direct
        # Core frame IDs start at f-1 in each new process; the same bytes may also be retried.
        wire_id = secrets.token_hex(16) if self.settings.protocol == "tagged" else None
        command = "TXID " + wire_id if wire_id is not None else ("RX" if direct else "TX")
        line = ("%s %s\n" % (command, b64url(frame))).encode("ascii")
        with self.link:
            port = self.port
            if port is None:
                return failed("down", "the port %s is not open" % self.settings.port)
            if not direct:
                while not self.answers.empty():  # disconnect notifications after the previous terminal reply
                    self.answers.get_nowait()
                if self.pending_file is not None:
                    try:
                        self.pending_file.touch(exist_ok=False)
                    except OSError as error:
                        return failed("send_failed", "could not record the pending TX in %s: %s" % (self.pending_file, error))
                self.tx_state = "waiting"
                self.tx_id = wire_id
            began = self.given_at = time.monotonic()
        if not self.hand_over(frame_id, frame):
            # The core cancelled it while the answer it would owe was being recorded: nothing was written, so no
            # answer is owed, and the record of one goes before there is room again.
            if not direct:
                with self.link:
                    self.tx_id = None
                self.retire_answer()
            return failed("cancelled", "cancelled before it was given to the modem: nothing was sent")
        try:
            try:
                if port.write(line) != len(line):
                    raise OSError("short serial write")
            except (OSError, ValueError, TypeError, AttributeError) as error:
                # Do not grant new credit for this failed handle before the reader reopens it.
                with self.link:
                    closing = self._take_port(port)
                    if wire_id is not None:
                        self.tx_id = None
                # A failed write may already have handed bytes to the modem.
                self._close_port(closing)
                return failed("send_failed", "the %s could not be written to: %s" % ("line" if direct else "modem", error))
            if direct:
                # Nobody answers on a line: the frame is sent when it is written and its time at the rate has passed, so
                # the next one is not written into a line that still carries this one.
                self.sleep(len(frame) / self.settings.rate - (time.monotonic() - began))
                return {"t": "sent", "id": frame_id}
            try:
                said = self.answers.get(timeout=self.settings.answer)
            except queue.Empty:
                return failed("send_failed", "the modem did not answer within %g seconds: whether the frame went is not known"
                              % self.settings.answer)
            if said is None:
                return failed("send_failed", "the port went away before the modem answered: whether the frame went is not known")
        finally:
            if wire_id is not None:
                # A stale answer (including one arriving just as the wait expires) cannot acquire the next credit.
                with self.link:
                    self.tx_id = None
                    self.tx_state = "idle"
        if wire_id is None:
            self.retire_answer()
        if said.split(None, 1)[0] in ("TXOK", "TXOKID"):
            self.refused = 0
            # A modem answers when it has the frame, not when the air has carried it: the next one waits for this one's
            # time at the rate, as on a line. One that sent the next at once lost frames without a TXERR (the field
            # test of 9 December 2026, Zigbee from a C6 modem).
            self.sleep(len(frame) / self.settings.rate - (time.monotonic() - began))
            if self.settings.link_ack:
                self.say({"t": "sent", "id": frame_id})
                return {"t": "link_ack", "id": frame_id}
            return {"t": "sent", "id": frame_id}
        if said.split(None, 1)[0] in ("TXERR", "TXERRID"):
            self.refused += 1
            if self.refused >= REFUSED_DOWN:
                # Said before the frame is answered, so the core sees the down first, and the frames that wait wait
                # because of it.
                with self.link:
                    self.refused_down = True
                    self.status(False, "the modem refused %d frames in a row, the last with %s: the medium does not reach "
                                "the other end now. No frame is given until the transport is started again"
                                % (self.refused, said[:120]))
        return failed("send_failed", "the modem said %s" % said[:200])

    def run(self):
        for line in sys.stdin:
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            kind = message.get("t")
            if kind == "hello":
                if message.get("probe"):
                    self.say(self.describe())
                    continue
                if self.settings is not None:
                    continue
                try:
                    self.start(message.get("state_dir"))
                except SettingError as error:
                    note(str(error))
                    sys.exit(1)
                self.say(self.describe())
                threading.Thread(target=self.hear, daemon=True).start()
                threading.Thread(target=self.speak, daemon=True).start()
            elif kind == "send":
                if self.settings is None:
                    self.sends_read += 1
                    self.say({"t": "error", "id": message.get("id"), "code": "down", "message": "the transport was not started"})
                    continue
                self.given(message.get("id"))
                self.sends.put(message)
            elif kind == "cancel":
                self.cancel(message.get("id"))
            elif kind == "stop":
                break
        self.stopping = True
        with self.link:
            closing = self._take_port(self.port)
        self._close_port(closing)


def main():
    # UTF-8, as contract 3 asks, whatever code page a pipe gets on Windows.
    sys.stderr.reconfigure(encoding="utf-8", errors="backslashreplace")
    Modem().run()


if __name__ == "__main__":
    main()

"""Opt-in local monitoring. Only the active owner observes its own state.

A reader needs neither a runtime nor a lock. The snapshot is a small, closed
schema of counts and enums, never a dump of the home or of a worker result.
The steady clock catches a calendar step; both clocks must agree on freshness.
"""

import errno
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import threading
import time

from . import storage
from .contact import action_key, answered_posts
from .runtime import LOCAL_STATUS, PRESENCE_TTL, outbox_outcome

FILE = LOCAL_STATUS
VALID_FOR = 30
HEARTBEAT = 10
READ_TRIES = 10
READ_PAUSE = 0.020
# A status write never holds its owner (a review of 14 December 2026). The home's other files are tried for two
# seconds while another program holds them; this one twice at a sample and for a quarter of a second at the goodbye,
# with storage's pause between the tries. What could not be put in place is dropped: the last good snapshot stays
# and expires, and the next sample tries again.
SAMPLE_TRIES = 2
GOODBYE_TRIES = 6
_MEDIA = ("lan", "tcp", "serial", "bt", "ble", "sim-radio", "earshot", "qrcast", "other")
_SENDS = ("confirmed", "queued", "handed_over", "unknown", "bytes", "confirmed_ms")
_COUNTERS = {
    "pokes": {"unanswered", "live"},
    "outbox": {"pending", "unknown"},
    "transports": {"up", "down"},
    "carry": {"awaiting_receipt", "unknown"},
    "wake": {"active", "uncertain"},
}
_ENUMS = {
    "board": {"off", "listening", "retrying"},
    "lan": {"off", "requested"},
    "presence": {"off", "published", "failed", "unknown"},
}


def _steady():
    """The steady clock the format names, in seconds. The writer and the reader read it here and nowhere else.

    On Windows that is QueryPerformanceCounter over its frequency, which time.perf_counter is in every Python this
    runs on, the same for every process. time.monotonic is that counter only from Python 3.13 and GetTickCount64
    before, so a writer and a reader on either side of 3.13 judged one field by two clocks (a review of 14 December
    2026). Elsewhere the monotonic clock, which is CLOCK_MONOTONIC on Linux.
    """
    return time.perf_counter() if storage.is_windows() else time.monotonic()


def _integer(value):
    return type(value) is int and 0 <= value < 2**53


def _unique(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate status field")
    return fields


def _unsigned(token):
    """A count is written without a sign. -0 is no spelling of zero here, and nothing below zero is a count."""
    if token.startswith("-"):
        raise ValueError("signed status number")
    return int(token)


def _valid(row):
    if not isinstance(row, dict):
        return False
    fields = {"version", "generation", "sequence", "observed_at", "steady_s",
              "valid_for_s", "owner", "listeners", "presence", *_COUNTERS}
    # v1 remains readable. Emitting the extra counters opts into v2, so
    # older readers degrade to unknown instead of misinterpreting the row.
    if row.get("version") == 2:
        fields.add("sends")
        sends = row.get("sends")
        if not isinstance(sends, dict) or not sends or not set(sends).issubset(_MEDIA):
            return False
        for group in sends.values():
            if (not isinstance(group, dict) or set(group) != set(_SENDS)
                    or any(type(n) is not int or not 0 <= n < 2**63 for n in group.values())):
                return False
    if set(row) != fields:
        return False
    if not all(_integer(row[k]) for k in ("version", "sequence", "observed_at", "steady_s", "valid_for_s")):
        return False
    if row["version"] not in (1, 2) or row["valid_for_s"] != VALID_FOR or row["owner"] not in ("running", "stopped"):
        return False
    if not isinstance(row["generation"], str) or not re.fullmatch("[a-f0-9]{16}", row["generation"]):
        return False
    listeners = row["listeners"]
    if not isinstance(listeners, dict) or set(listeners) != {"board", "lan"}:
        return False
    if not all(isinstance(v, str) and v in _ENUMS[k] for k, v in dict(listeners, presence=row["presence"]).items()):
        return False
    for kind, keys in _COUNTERS.items():
        counts = row[kind]
        if counts in (None, "error"):
            continue
        if not isinstance(counts, dict) or set(counts) != keys or not all(_integer(n) for n in counts.values()):
            return False
    return True


def _elsewhere(home):
    """Whether a home is plainly no folder on this machine: on Windows a path that starts with two separators and
    names no drive, which is a share on another machine, a pipe or a device. A reading never goes to the network for
    a home, and never opens such a name (a review of 14 December 2026)."""
    if not storage.is_windows():
        return False
    path = os.fspath(home)
    if not isinstance(path, str):
        return False
    path = path.replace("/", "\\")
    return path.startswith("\\\\") and re.match(r"\\\\[?.]\\[A-Za-z]:(?:\\|$)", path) is None


def _read_once(path):
    """The first 4097 bytes of the file at this name, in one try, or OSError.

    A regular file and nothing else (a review of 14 December 2026). The name is looked at before it is opened, so a
    link at it is not followed and a pipe or a device is never opened: a reading must not wait for a writer that is
    not there, and the reader waited in the open itself. Where the system can refuse a link and a wait at the open
    it is asked to, and what was opened is looked at once more. A file that a sync client keeps is a regular file
    here, also while it is a placeholder.
    """
    if not stat.S_ISREG(os.lstat(path).st_mode):
        raise OSError(errno.EINVAL, "not a regular file")
    handle = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOCTTY", 0))
    try:
        if not stat.S_ISREG(os.fstat(handle).st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
        parts, wanted = [], 4097
        while wanted:
            part = os.read(handle, wanted)
            if not part:
                break
            parts.append(part)
            wanted -= len(part)
        return b"".join(parts)
    finally:
        os.close(handle)


def _snapshot(path):
    # A Windows reader can briefly meet the owner's atomic rename.
    for attempt in range(READ_TRIES):
        try:
            return _read_once(path)
        except OSError as error:
            sharing = isinstance(error, PermissionError) or getattr(error, "winerror", None) in (32, 33)
            if not sharing or not storage.is_windows() or attempt == READ_TRIES - 1:
                raise
            time.sleep(READ_PAUSE)


def read_status(home):
    """Never create a home. Never show old counters as current, even after a clock change."""
    try:
        if _elsewhere(home):
            raise OSError(errno.EINVAL, "not a home on this machine")
        raw = _snapshot(Path(home) / FILE)
        if len(raw) > 4096:
            raise ValueError()
        row = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_int=_unsigned)
        if not _valid(row):
            raise ValueError()
    except (FileNotFoundError, NotADirectoryError):
        # Nothing at the name, or no folder on the way to it, which a home that is itself a file is as well: one
        # answer for it on every system (a review of 14 December 2026).
        return {"state": "unknown", "reason": "no_snapshot"}
    except (OSError, ValueError, RecursionError):
        return {"state": "unknown", "reason": "unreadable"}
    last = {"observed_at": row["observed_at"], "generation": row["generation"], "sequence": row["sequence"]}
    # A verified shape saying goodbye remains stopped across a reboot.
    if row["owner"] == "stopped":
        return dict(last, state="stopped")
    wall = int(time.time()) - row["observed_at"]
    steady = int(_steady()) - row["steady_s"]
    if min(wall, steady) < 0 or abs(wall - steady) > 2:
        return dict(last, state="unknown", reason="clock_changed")
    if max(wall, steady) >= VALID_FOR:
        return dict(last, state="unknown", reason="stale")
    return dict(row, state="current")


def _wake(home):
    path = Path(home) / "wake.sqlite3"
    if not path.exists():
        return None
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.05)
    try:
        counts = dict(con.execute("SELECT state, count(*) FROM rounds WHERE state IN ('dispatching','uncertain') GROUP BY state"))
        return {"active": counts.get("dispatching", 0), "uncertain": counts.get("uncertain", 0)}
    finally:
        con.close()


def _wake_status(rt):
    """Report unavailable automatic work without stopping a receipt reader or the ordinary listener."""
    counts = _wake(rt.home)
    if counts and counts["uncertain"]:
        # Preserve this more specific alarm even when a new worker could not be started.
        return counts
    if rt.__dict__.get("_wake_start_failed"):
        return "error"
    service = rt.__dict__.get("_wake_service")
    if service is None:
        return counts
    until = service.config.get("expires_at")
    thread = service.thread
    if (service.stop.is_set() or (until is not None and time.time() >= until)
            or (thread is not None and thread.ident is not None and not thread.is_alive())):
        # The webhook thread can still be alive to collect receipts after the grant expired.
        return "error"
    return counts


def _pokes(rt, now):
    # One pass over both outboxes even for a busy board. Forgotten answers
    # leave their mark in effects, and LAN answers have only that mark.
    with rt.lock:
        records = rt.pokes._state()["pokes"]
        made = {row.get("action_key") for row in rt.outbox.values()}
        made.update(k for k, v in rt.effects.items() if isinstance(v, dict) and v.get("action_kind") == "contact_reply")
        replied = answered_posts(rt.outbox, rt.effects)
    live = [pid for pid, record in records.items() if rt.pokes._left(record, now) > 0]
    board = rt._board_identity()
    unanswered = sum(
        action_key(rt.keys.hash, board, pid) not in made
        and pid not in replied
        for pid in live
    )
    return {"live": len(live), "unanswered": unanswered}


def _outbox(rt):
    with rt.lock:
        pending = rt.outbox_pending()
    return {"pending": len(pending), "unknown": sum(outbox_outcome(row) in ("attempted", "unknown") for row in pending)}


def _carry(service):
    # service.outbox() would construct the carry state if it was never used.
    with service.lock:
        if service.state is None:
            return None
        statuses = [row["outcome"] for row in service.outbox()]
    return {"awaiting_receipt": statuses.count("waiting"), "unknown": statuses.count("unknown")}


def _count(fn, *args):
    """One group's counts, or "error" when they could not be had.

    Whatever goes wrong in a group costs that group and no other (a review of 14 December 2026). An error of a kind
    that was not on the list here, as from one row of the outbox that is no object, ended the whole sample, and
    nothing was written at all. Counts that are no counts are an error as well, or the writer refuses its own row.
    """
    try:
        counts = fn(*args)
    except Exception:
        return "error"
    if counts is None or isinstance(counts, dict) and all(_integer(n) for n in counts.values()):
        return counts
    return "error"


def _links(service):
    states = service.status()
    up = sum(value == "up" for value in states.values())
    return {"up": up, "down": len(states) - up}


def observe(rt, lan=False):
    """Local observations only. Never start a transport, poll, wake, or publish."""
    now = int(time.time())
    service = rt.__dict__.get("transport_service_")
    if getattr(rt, "_transport_start_failed", False):
        links = carry = "error"
    elif service is None:
        links = carry = None
    else:
        links, carry = _count(_links, service), _count(_carry, service)
    pokes = rt.__dict__.get("_pokes")
    board = "off"
    if pokes is not None and pokes.running:
        board = "listening" if pokes.board_ready and not pokes.retrying else "retrying"
    presence = "off"
    if getattr(rt, "presence_failed", False):
        presence = "failed"
    elif rt.presence_ok_at and 0 <= now - int(rt.presence_ok_at) < PRESENCE_TTL:
        presence = "published"
    elif rt.listener is not None or rt.presence_at:
        presence = "unknown"
    return {"listeners": {"board": board, "lan": "requested" if lan else "off"}, "presence": presence,
            "pokes": _count(_pokes, rt, now), "outbox": _count(_outbox, rt),
            "transports": links, "carry": carry,
            "wake": _count(_wake_status, rt)}


class Monitor:
    """One writer per owner. An observation failure never stops the listener."""

    def __init__(self, runtime, lan=False):
        self.rt = runtime
        self.lan = lan
        self.generation = secrets.token_hex(8)
        self.sequence = 0
        self.stop = threading.Event()
        # Never keep a delivery or a listener waiting on a status file's fsync.
        self.writing = threading.Lock()
        self.last = None
        self.written = 0
        self.failed = False
        self.counters = threading.Lock()
        self.sends = {}

    def sent(self, via, outcome, size, elapsed_ms):
        """Count completed calls, never their bodies, marks, keys or destination names.

        What is no count is not counted (a review of 14 December 2026): a size that is no whole number from zero
        up, a time that is no number, or a sum past what the format holds leaves the counters as they were. One
        such value made every later row one the writer itself refused, and nothing more was written until the owner
        was started again. A time is rounded to whole milliseconds, a half to the even one, and is never below zero.
        """
        if outcome not in ("confirmed", "queued", "handed_over", "unknown"):
            return
        if type(size) is not int or size < 0:
            return
        if type(elapsed_ms) is float and elapsed_ms == elapsed_ms and abs(elapsed_ms) != float("inf"):
            elapsed_ms = round(elapsed_ms)
        if type(elapsed_ms) is not int:
            return
        medium = via if isinstance(via, str) and via in _MEDIA else "other"
        with self.counters:
            row = dict(self.sends.get(medium) or dict.fromkeys(_SENDS, 0))
            row[outcome] += 1
            row["bytes"] += size
            if outcome == "confirmed":
                row["confirmed_ms"] += max(0, elapsed_ms)
            if all(n < 2**63 for n in row.values()):
                self.sends[medium] = row

    def _say(self, line):
        # To the owner's log, and never further: a logger that fails costs the line and nothing else.
        try:
            self.rt.log(line)
        except Exception:
            pass

    def _write(self, values, owner, tries):
        self.sequence += 1
        row = dict(values, version=2 if "sends" in values else 1, generation=self.generation, sequence=self.sequence, owner=owner,
                   observed_at=int(time.time()), steady_s=int(_steady()), valid_for_s=VALID_FOR)
        if not _valid(row):
            raise ValueError("local status shape")
        try:
            self.rt._save_json(FILE, row, tries=tries)
        except BaseException:
            # Dropped, and nothing of it left behind: the temporary file of a write that did not get there lay in the
            # home until the next owner tidied it (a review of 14 December 2026). The next write makes its own.
            try:
                os.unlink(self.rt._path(FILE + ".tmp"))
            except Exception:
                pass
            raise
        self.last = values
        self.written = row["steady_s"]
        self.failed = False

    def sample(self):
        if self.stop.is_set() or self.rt.home_released:
            return
        try:
            values = observe(self.rt, self.lan)
            with self.counters:
                if self.sends:
                    values["sends"] = {name: row.copy() for name, row in self.sends.items()}
            if self.last != values or _steady() - self.written >= HEARTBEAT:
                with self.writing:
                    if not self.stop.is_set() and not self.rt.home_released:
                        self._write(values, "running", SAMPLE_TRIES)
        except Exception as error:
            if not self.failed:
                self._say("local status unavailable (%s)" % type(error).__name__)
            self.failed = True

    def _run(self):
        while not self.stop.wait(2):
            self.sample()

    def start(self):
        """The first sample now, and the rest from a thread of its own.

        An observer only: what cannot be started here is said and left, and the owner goes on as it would have
        without one (a review of 14 December 2026). A thread that could not be made, or a first sample whose
        failure could not even be said, ended the command before it had done anything.
        """
        if self.rt.__dict__.get("_local_monitor") is not None:
            raise RuntimeError("This owner already has a local monitor.")
        self.rt._local_monitor = self
        try:
            self.sample()
            threading.Thread(target=self._run, daemon=True, name="aamio-local-status").start()
        except Exception as error:
            self._say("local status unavailable (%s)" % type(error).__name__)

    def close(self):
        """The goodbye, once: what was last written, said again as stopped.

        The runtime calls this on its way out, after its listener and its transports have stopped and before it
        lets go of the home. Whatever the goodbye raises stays here (a review of 14 December 2026): anything but
        the two errors expected of it left the home taken.
        """
        with self.writing:
            if not self.stop.is_set():
                self.stop.set()
                if self.last is not None and not self.rt.home_released:
                    try:
                        self._write(self.last, "stopped", GOODBYE_TRIES)
                    except Exception:
                        self._say("local status could not be closed; the last sample will expire")

"""An observer never opens a Runtime, payload, identity, transport or spool."""
from collections import deque
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time

from . import results

LABEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,30}")
SCHEMA = {"bridge": {"queued", "handed_over", "tx_unknown"}, "relay": {"queued", "confirmed"}}
FILE = "aamio-monitor-feed.json"
LIMIT = 2048
# The two clocks of the capture that stored a feed sample, kept beside it in the feed file.
STAMP = ("stored_at", "steady_s")
# How long an "owner replaced" alert stays in a view that keeps running.
STICKY = 300
# The status versions whose members this view knows.
VERSIONS = (1, 2)


def _steady():
    """The steady clock the status format names: QueryPerformanceCounter on Windows, CLOCK_MONOTONIC on Linux."""
    return time.perf_counter() if os.name == "nt" else time.monotonic()


def distinct(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError("duplicate field")
    return values


def check(row):
    if not isinstance(row, dict) or row.get("kind") not in ("bridge", "relay"):
        raise ValueError("kind")
    kind = row["kind"]
    if set(row) != SCHEMA[kind] | {"kind", "version", "state", "observed_at"}:
        raise ValueError("schema")
    if any(type(row[k]) is not int or not 0 <= row[k] < 2**63 for k in SCHEMA[kind] | {"version", "observed_at"}):
        raise ValueError("counter")
    if row["version"] != 1 or row["state"] not in (("sampled",) if kind == "relay" else ("up", "stopped")):
        raise ValueError("state")
    return row


def feed(raw):
    if not 0 < len(raw) <= LIMIT:
        raise ValueError("length")
    return check(json.loads(raw.decode("utf-8-sig"), object_pairs_hook=distinct))


def read_feed(path):
    """The stored sample, with the calendar and steady clocks of the capture that stored it."""
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("regular feed only")
    with path.open("rb") as f:
        raw = f.read(LIMIT + 1)
    if not 0 < len(raw) <= LIMIT:
        raise ValueError("length")
    row = json.loads(raw.decode("utf-8"), object_pairs_hook=distinct)
    if not isinstance(row, dict) or any(type(row.get(k)) is not int or not 0 <= row[k] < 2**63 for k in STAMP):
        raise ValueError("stamp")
    stamp = {k: row.pop(k) for k in STAMP}
    return dict(check(row), **stamp)


def _retry_io(action, *args):
    """A Windows reader may briefly deny replacement. Limit waits and preserve the last good sample."""
    for attempt in range(6):
        try:
            return action(*args)
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.02 * (attempt + 1))


def write_latest(path, row, clock, reader, stamp=False):
    path.parent.mkdir(exist_ok=True, mode=0o700)
    try:
        old = _retry_io(reader, path)
    except (FileNotFoundError, ValueError):
        # Nothing stored, or nothing this version can read: the new sample takes its place.
        old = None
    if old and old["kind"] != row["kind"]:
        raise ValueError("inconsistent source")
    # Older than the stored sample is refused, unless the stored one lies ahead of this machine's calendar clock:
    # after the clock was set back, every later sample was refused until the clock caught up (a review of 14
    # December 2026).
    if old and old[clock] > row[clock] and old[clock] <= int(time.time()):
        raise ValueError("older than the stored sample")
    if stamp:
        row = dict(row, stored_at=int(time.time()), steady_s=int(_steady()))
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".observe-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as writer:
            json.dump(row, writer, separators=(",", ":"))
            writer.flush()
            os.fsync(writer.fileno())
        _retry_io(os.replace, temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def record(folder, kind, stream):
    data = stream.read(results.MAX_INPUT + 1)
    if len(data) > results.MAX_INPUT:
        raise ValueError("oversized result")
    raw = json.loads(data.decode("utf-8-sig"), object_pairs_hook=distinct)
    row = results.project(kind, raw)
    write_latest(Path(folder) / results.RESULT, row, "recorded_at", lambda p: results.read_result(p, distinct))


def capture(folder, stream, say=None):
    """Dedicated private directory with a single writer. Never select a payload or database path.

    A line that is no sample, an old sample, or one that cannot be stored now is said once for each reason and
    skipped; the last good sample stays. The capture ended at the first such line, and whatever wrote into its pipe
    ended at its next write (a review of 14 December 2026). An observer never ends what it observes.
    """
    folder = Path(folder)
    taken = 0
    said = set()
    while True:
        raw = stream.readline(LIMIT + 1)
        if not raw:
            if not taken:
                raise ValueError("missing sample")
            return taken
        if len(raw) > LIMIT and not raw.endswith(b"\n"):
            # The rest of an over-long line is no sample either.
            while raw and not raw.endswith(b"\n"):
                raw = stream.readline(LIMIT + 1)
            raw = b""
        try:
            row = feed(raw)
            if not 0 <= int(time.time()) - row["observed_at"] < 30:
                raise ValueError("stale")
            write_latest(folder / FILE, row, "observed_at", read_feed, stamp=True)
            taken += 1
        except (OSError, ValueError, RecursionError) as error:
            # This program's own words, or the kind of error: never a piece of the line.
            reason = str(error) if type(error) is ValueError else type(error).__name__
            if say is not None and reason not in said:
                said.add(reason)
                say("sample not taken (%s); the last good sample stays" % reason)


def sources(homes, feeds, records=()):
    result = {}
    for kind, items in [("home", homes), ("feed", feeds), ("result", records)]:
        for item in items:
            name, sep, path = item.partition("=")
            if not sep or not path.strip() or not LABEL.fullmatch(name) or name in result or len(result) >= 24:
                raise ValueError("Use up to 24 unique local LABEL=DIR inputs")
            result[name] = kind, Path(path)
    if not result:
        raise ValueError("Select at least one --home LABEL=DIR")
    return result


def home_reader():
    """Only home snapshots require the core's local status API."""
    from aamio.local_status import read_status
    if not callable(read_status):
        raise ImportError("Missing local status reader")
    return read_status


def inspect(kind, folder, *, on_generation=None):
    try:
        if kind == "result":
            return _retry_io(results.observe, folder, distinct)
        if kind == "home":
            read_status = home_reader()
            row = read_status(folder)
            # Never persist or expose the owner's random local generation identifier.
            if on_generation is not None and "generation" in row:
                on_generation(row["generation"])
            if row["state"] != "current":
                # When it was last written is kept: the first thing one asks of a stopped or stale owner.
                when = {"observed_at": row["observed_at"]} if "observed_at" in row else {}
                return {"kind": "home", "state": row["state"], "reason": row.get("reason", "stopped"), **when}
            # Only versions whose members this view knows. A later core may return a later version as current, and
            # what its new members say was left out here, or a changed member ended the whole view (a review of 14
            # December 2026).
            if row.get("version") not in VERSIONS:
                return {"kind": "home", "state": "unknown", "reason": "unsupported_version"}
            keys = ("observed_at", "state", "listeners", "presence", "transports", "outbox", "pokes", "carry", "wake", "sends")
            view = {"kind": "home", **{k: row[k] for k in keys if k in row}}
            # The owner's first write comes before its command has started any listener, so it says nothing yet of
            # board, presence or transports, and read as fine at every start of a crash loop.
            if row.get("sequence") == 1:
                view["starting"] = True
            return view
        row = _retry_io(read_feed, folder / FILE)
        # Both clocks of the capture, as the core reads its own snapshot: a calendar clock set back made the old
        # sample of a writer long gone fresh again (a review of 14 December 2026).
        wall = int(time.time()) - row.pop("stored_at")
        steady = int(_steady()) - row.pop("steady_s")
        if min(wall, steady) < 0 or abs(wall - steady) > 2:
            return {"kind": row["kind"], "state": "unknown", "reason": "clock_changed"}
        if max(wall, steady) >= 30 or not 0 <= int(time.time()) - row["observed_at"] < 30:
            return {"kind": row["kind"], "state": "unknown", "reason": "stale"}
        return row
    except (OSError, ValueError, RecursionError):
        return {"kind": kind, "state": "unknown", "reason": "unreadable"}


def alerts(row):
    if "recorded_at" in row:
        if row.get("unknown_attempts"):
            return ["unresolved MQTT attempts in recorded history"]
        return [] if row["state"] in ("ok", "saved", "confirmed") else [results.headline(row)]
    if row["state"] in ("stopped", "unknown"):
        return [row.get("reason", row["state"])]
    if row["kind"] == "bridge":
        return ["unconfirmed modem attempts in this session"] if row["tx_unknown"] else []
    if row["kind"] == "relay":
        return []
    reasons = ["owner starting"] if row.get("starting") else []
    for medium, counters in sorted(row.get("sends", {}).items()):
        if counters["unknown"]:
            reasons.append(medium + " unknown send outcomes in this session")
    if row["pokes"] == "error":
        reasons.append("pokes unavailable")
    for name, field in (("transports", "down"), ("carry", "unknown"), ("outbox", "unknown"), ("wake", "uncertain")):
        data = row[name]
        if data == "error":
            reasons.append(name + " unavailable")
        elif data and data[field]:
            reasons.append(name + " " + field)
    # What is fine is named; any other word alerts.
    if row["listeners"]["board"] not in ("off", "listening"):
        reasons.append("board " + row["listeners"]["board"])
    if row["presence"] not in ("off", "published"):
        reasons.append("presence " + row["presence"])
    return reasons


def count(row, group, key):
    values = row.get(group)
    return values[key] if isinstance(values, dict) else None


def pressure(row):
    if "recorded_at" in row or row["state"] in ("stopped", "unknown"):
        return None
    if row["kind"] != "home":
        return row["queued"]
    if row["carry"] == "error" or row["outbox"] == "error":
        return None
    values = [count(row, "carry", "awaiting_receipt"), count(row, "outbox", "pending")]
    return sum(x for x in values if x is not None) if any(x is not None for x in values) else None


def describe(row):
    if "recorded_at" in row:
        return results.summary(row)
    if row["state"] in ("stopped", "unknown"):
        return row.get("reason", row["state"])
    if row["kind"] == "relay":
        return f'{row["queued"]} queued, {row["confirmed"]} confirmed stored (local counts only, no delivery proof)'
    if row["kind"] == "bridge":
        return f'{row["queued"]} queued, {row["handed_over"]} handed over, {row["tx_unknown"]} uncertain'
    labels = [("pokes", "unanswered"), ("transports", "up"), ("transports", "down"),
              ("outbox", "unknown"), ("carry", "unknown"), ("wake", "uncertain")]
    fields = [f'{name} {field} {n}' for name, field in labels if (n := count(row, name, field)) is not None]
    presence = f'presence {row["presence"]}'
    if row["presence"] == "published":
        # The status has no member for the inbox: published says the address went out, not that it is read.
        presence += " (inbox reading not observed)"
    head = ["starting: first sample, taken before its listeners ran"] if row.get("starting") else []
    return "   |   ".join([*head, f'board {row["listeners"]["board"]}', presence, *fields])


def media(row):
    for name, counters in sorted(row.get("sends", {}).items()):
        n = counters["confirmed"]
        mean = f'{counters["confirmed_ms"] / n:.0f} ms' if n else "-"
        total = n + counters["unknown"] + counters["queued"] + counters["handed_over"]
        yield (name, total, n, counters["unknown"], counters["queued"], counters["handed_over"], counters["bytes"], mean)


class History:
    """A bounded in-memory history per source. Repeated observations are never summed as events."""
    def __init__(self, inputs, size=120, clock=time.monotonic):
        self.inputs = inputs
        self.values = {name: deque(maxlen=size) for name in inputs}
        self.previous = set()
        self.generations = {}
        self.restarts = {name: 0 for name in inputs}
        self.replaced_at = {name: None for name in inputs}
        self.clock = clock

    def poll(self):
        current = {}
        problems = set()
        now = self.clock()
        for label, (kind, folder) in self.inputs.items():
            def remember(generation):
                old = self.generations.get(label)
                if old is not None and old != generation:
                    self.restarts[label] += 1
                    self.replaced_at[label] = now
                    self.values[label].clear()
                self.generations[label] = generation

            try:
                row = inspect(kind, folder, on_generation=remember)
                reasons, waiting = alerts(row), pressure(row)
            except Exception as error:
                # One source that cannot be shown costs that source and no other, and is an alert. It was a
                # traceback that ended the view, with the exit code an alert has (a review of 14 December 2026).
                row = {"kind": kind, "state": "unknown", "reason": "monitor_error"}
                reasons, waiting = ["monitor_error (%s)" % type(error).__name__], None
            if self.restarts[label]:
                # Said for a while and counted on the row: a replaced owner was one reading's alert, two seconds
                # in a window, and a crash loop showed as a row that was fine between its flashes.
                row = dict(row, restarts=self.restarts[label])
                if now - self.replaced_at[label] < STICKY:
                    reasons.append(f"owner replaced ({self.restarts[label]} since monitoring started)")
            self.values[label].append(waiting)
            current[label] = row
            problems.update(label + ": " + reason for reason in reasons)
        change = sorted(problems - self.previous)
        cleared = sorted(self.previous - problems)
        self.previous = problems
        return {"observed_at": int(time.time()), "nodes": current, "alerts": sorted(problems),
                "new_alerts": change, "cleared_alerts": cleared}

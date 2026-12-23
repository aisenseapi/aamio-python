"""A log of file transfers, one JSON line per event, written only to the file --log names.

A line says what happened and to which transfer: the time, the event, the partner's local name
and the first eight characters of its key, the transfer's id, name, size and SHA-256, and where a
received file was stored. Never a key, a token or what a file holds. Every line is flushed to
disk before the transfer goes on, and on Linux and macOS a new log is readable by its owner only.

The first line has to be written: it shows the log can be kept at all, and a transfer whose owner
asked for a log does not begin without one. A later line that cannot be written is said on
stderr and the transfer goes on, since by then a file may be stored or delivered, and the
partner and the terminal are told of that whatever the log can take.
"""
import json
import os
import sys
import time

FIELDS = ("id", "name", "size", "sha256")


class TransferLog:
    def __init__(self, path=None, mode=None, partner=None, key=None):
        self.path = os.fspath(path) if path is not None else None
        self.base = {"mode": mode, "partner": partner, "key8": (key or "")[:8] or None}
        self.known = {}
        self.written = 0   # lines that reached the file

    def event(self, event, frame=None, **extra):
        """One line for the event, or None without a log. A frame's id, name, size and SHA-256 are
        kept, so a later line of the same transfer, an error too, says which transfer it was."""
        if isinstance(frame, dict):
            self.known.update({key: frame[key] for key in FIELDS if key in frame})
        if self.path is None:
            return None
        now = time.time()
        row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "event": event}
        row.update(self.base)
        row.update(self.known)
        row.update({key: value for key, value in extra.items() if value is not None})
        line = (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
            try:
                os.write(fd, line)
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError as error:
            if not self.written:
                raise
            # The line after a file was stored went out of receive as an error, with the file unsaid and the sender
            # never told; the one after the sender had its word ended send with an error for a delivered file (the
            # release check of 11 December 2026).
            print(f"The line {event} did not reach the log {self.path} ({error}). The transfer continues.",
                  file=sys.stderr, flush=True)
            return None
        self.written += 1
        return row

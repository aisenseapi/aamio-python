"""Project a single, explicitly supplied CLI result onto a closed local schema."""
import json
from pathlib import Path
import stat
import time

RESULT = "aamio-monitor-result.json"
MAX_INPUT = 256 * 1024
MAX_AGE = 86400
FAILURES = ("unknown", "refused", "conflict", "too_large", "expired", "quota",
            "storage_error", "conflicting_part", "bad_file", "journal_full", "journal_damaged", "disk_full")
TRANSFER = ("saved", "paused", "partial", *FAILURES)
MQTT = ("not_sent", "confirmed", "unknown", "empty", "ignored", "stale", "no_fresh_sample", "stopped")
KEYS = {"kind", "mode", "state", "version", "recorded_at"}


def require(ok):
    if not ok:
        raise ValueError("unexpected report")


def amount(n):
    require(type(n) is int and 0 <= n < 2**63)
    return n


def validate(row):
    require(type(row) is dict and KEYS <= row.keys())
    require(amount(row["version"]) == 1)
    amount(row["recorded_at"])
    state, mode = row["state"], row["mode"]
    if row["kind"] == "mqtt":
        if "unknown_attempts" in row:
            require(mode == "journal" and amount(row["unknown_attempts"]) <= 4096)
            require(row.keys() == KEYS | {"unknown_attempts"})
        else:
            require(row.keys() == KEYS)
        require(state in MQTT and mode in ("journal", "sample"))
        require(mode != "journal" or state in ("empty", "unknown", "confirmed"))
    elif row["kind"] == "files":
        if mode == "transfer":
            require(row.keys() == KEYS | {"payload_bytes"} and state in TRANSFER)
            if row["payload_bytes"] is not None:
                amount(row["payload_bytes"])
        else:
            require(row.keys() == KEYS | {"payload_bytes", "items", "saved", "conflicts"})
            require(mode in ("preview", "apply") and state in ("ok", "review", "unknown", "refused"))
            require(amount(row["saved"]) + amount(row["conflicts"]) <= amount(row["items"]) <= 32)
            require(amount(row["payload_bytes"]) == 0 or mode == "apply")
            require(not row["saved"] or mode == "apply")
            require(not row["conflicts"] or state != "ok")
    else:
        raise ValueError("unknown report")
    return row


def project(kind, raw):
    require(type(raw) is dict)
    row = dict(version=1, kind=kind, recorded_at=int(time.time()))
    if kind == "mqtt":
        state = raw.get("status")
        journal = "last_seq" in raw and state in ("empty", "confirmed", "unknown")
        if journal:
            last = amount(raw["last_seq"])
            require(state != "confirmed" or last > 0)
            if "history" in raw:
                entries = raw["history"]
                require(type(entries) is list and len(entries) <= 4096)
                for step in entries:
                    require(type(step) is dict and step.get("status") in ("not_sent", "confirmed", "unknown"))
                    require(amount(step.get("attempt")) > 0 and amount(step.get("seq")) > 0)
                row["unknown_attempts"] = sum(x["status"] == "unknown" for x in entries)
        elif state in ("confirmed", "unknown", "not_sent"):
            require(amount(raw.get("seq")) > 0)
        require(journal or "history" not in raw)
        return validate(dict(row, mode="journal" if journal else "sample", state=state))
    require(kind == "files")
    mode = raw.get("mode", "transfer")
    row.update(mode=mode, state=raw.get("state"), payload_bytes=raw.get("payload_bytes"))
    if mode == "transfer":
        require("files" not in raw)
        if row["state"] == "saved":
            require(isinstance(raw.get("sha256"), str) and len(raw["sha256"]) == 64
                    and all(c in "0123456789abcdef" for c in raw["sha256"]))
    else:
        entries = raw.get("files")
        require(type(entries) is list and len(entries) <= 32)
        outcomes = []
        for entry in entries:
            require(type(entry) is dict and entry.get("state") in (*TRANSFER, "new", "unchanged", "not_attempted"))
            require(entry["state"] != "not_attempted" or mode == "apply" and row["state"] == "unknown")
            outcomes.append(entry["state"])
        if row["state"] == "ok":
            good = ("unchanged", "new" if mode == "preview" else "saved")
            require(all(s in good for s in outcomes))
        row.update(items=len(entries), saved=outcomes.count("saved"), conflicts=outcomes.count("conflict"))
    return validate(row)


def read_result(path, distinct):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("regular file only")
    with path.open("rb") as fh:
        data = fh.read(2049)
    require(len(data) <= 2048)
    return validate(json.loads(data.decode("utf-8"), object_pairs_hook=distinct))


def observe(folder, distinct):
    row = read_result(Path(folder) / RESULT, distinct)
    age = int(time.time()) - row["recorded_at"]
    if not 0 <= age < MAX_AGE:
        return {"kind": row["kind"], "state": "unknown", "reason": "stale record"}
    return row


def headline(row):
    if row["kind"] == "mqtt":
        what = "journal lookup" if row["mode"] == "journal" else "sample attempt"
        text = f'last {what} reported {row["state"]}'
        if "unknown_attempts" in row:
            text += f', {row["unknown_attempts"]} unknown in recorded history'
        return text
    return "last " + row["mode"] + " reported " + row["state"]


def summary(row):
    parts = [headline(row)]
    if "items" in row:
        parts.extend(f"{row[k]} {k}" for k in ("items", "saved", "conflicts"))
    if row.get("payload_bytes") is not None:
        parts.append(f'{row["payload_bytes"]} B sent in call')
    return ", ".join(parts)

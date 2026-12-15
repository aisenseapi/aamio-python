"""User-selected sends and one-way, non-recursive folder previews."""
from collections import Counter
from pathlib import Path
import sqlite3
import time

from .. import accept_rules
from ..files import digest
from ..transfer import TransferError

from .journal import observe, outgoing, receipt, remember_plan, verify_selection
from .protocol import (CHUNK, Refusal, describe, directory_id, fingerprint, folder, key_name,
                       length, offer, part, require, snapshot, valid_hash)


def record(item):
    return {"id": item["id"], "manifest": fingerprint(item)}


def progress(item, answer):
    require(isinstance(answer, dict), "bad_response")
    if answer == receipt(item):
        return {"state": "saved", "sha256": item["sha256"]}
    if answer.get("state") == "accept":
        require(answer.get("manifest") == fingerprint(item), "wrong_agreement")
        index = answer.get("next")
        length(item, index)
        return {"state": "partial", "next": index}
    state = answer.get("state")
    return {"state": state if state in ("refused", "conflict", "too_large", "expired", "quota", "storage_error",
                                       "conflicting_part", "bad_file", "journal_full", "journal_damaged",
                                       "disk_full") else "unknown"}


class Sender:
    def __init__(self, route, home, notice=None):
        self.route = route
        self.home = home
        self.notice = notice

    def lookup(self, transfer_id):
        item = outgoing(self.home, self.route.own, self.route.peer, transfer_id=transfer_id)
        status = progress(item, self.route.call("status", record(item)))
        observe(self.home, item, status["state"])
        return {"id": transfer_id, **status}

    def send(self, path, resume=None, width=CHUNK, pause=None, expected=None):
        path = Path(path)
        require(not folder(path.parent).is_relative_to(self.home), "home_is_private")
        data = snapshot(path)
        require(expected is None or expected == digest(data), "changed")
        own, peer = self.route.own, self.route.peer
        if resume is not None:
            item = outgoing(self.home, own, peer, transfer_id=resume)
            require(item["name"] == path.name and digest(data) == item["sha256"], "changed")
        else:
            item = offer(own, peer, path.name, data, width)
        anchor = record(item)
        biggest = None
        if item["count"]:
            biggest = dict(anchor, part=part(item, 0, data))
            biggest["part"]["index"] = item["count"] - 1
        self.route.check_plan(item, biggest)
        if resume is None:
            outgoing(self.home, own, peer, item=item)
        if self.notice:
            self.notice({"id": item["id"], "name": item["name"], "sha256": item["sha256"]})
        response = self.route.call("resume", anchor) if resume else self.route.call("offer", item)
        sent = 0
        indices = []
        while True:
            state = progress(item, response)
            summary = {"id": item["id"], "name": path.name, "payload_bytes": sent, "parts": indices}
            if state["state"] != "partial":
                observe(self.home, item, state["state"])
                return dict(summary, **state)
            describe(item, own, peer, int(time.time()))
            idx = state["next"]
            require(not indices or idx > indices[-1], "bad_sequence")
            if pause is not None and len(indices) >= pause:
                observe(self.home, item, "partial")
                return dict(summary, state="paused", next=idx)
            require(snapshot(path) == data, "changed")
            response = self.route.call("part", dict(anchor, part=part(item, idx, data)))
            sent += length(item, idx)
            indices.append(idx)

    def sync(self, directory, select, apply=False, width=CHUNK, plan_sha256=None):
        """Offer only new files. A pinned plan must match before the first offer."""
        require(not apply or plan_sha256 is not None, "plan_required")
        if plan_sha256 is not None:
            require(apply, "plan_requires_apply")
            valid_hash(plan_sha256)
        rules = accept_rules.parse_rules(["name=" + pattern for pattern in select])
        require(rules and all(set(r) == {"name"} for r in rules), "invalid_selection")
        directory = folder(directory)
        require(not directory.is_relative_to(self.home), "home_is_private")
        identity = directory_id(directory)
        basis = {"schema": "aamio-files-sync/1", "sender": self.route.own, "receiver": self.route.peer,
                 "directory": str(directory), "identity": identity, "width": width,
                 "patterns": sorted({rule["name"] for rule in rules})}
        preview = selection(directory, identity, rules)
        local = fingerprint(dict(basis, files=preview))
        if plan_sha256 is not None:
            # Even the names and hashes in a probe must stay with the reviewed partner.
            verify_selection(self.home, plan_sha256, local)
        require(preview, "empty_selection")
        for row in preview:
            if "state" in row:
                continue
            state = self.route.call("probe", dict(row)).get("state")
            require(state in ("new", "unchanged", "conflict", "too_large", "refused"), "unknown")
            row["state"] = state
        plan = fingerprint(dict(basis, files=preview))
        if not apply:
            remember_plan(self.home, plan, local)
        elif plan_sha256 is not None:
            # Another source file may have appeared or changed while waiting for the peer.
            if plan != plan_sha256 or local != fingerprint(dict(basis, files=selection(directory, identity, rules))):
                return {"mode": "apply", "state": "refused", "reason": "plan_changed",
                        "payload_bytes": 0, "files": []}
        sent = 0
        if apply:
            stopped = False
            for row in preview:
                if row["state"] != "new":
                    continue
                if stopped:
                    row["state"] = "not_attempted"
                    continue
                try:
                    require(directory_id(directory) == identity, "directory_changed")
                    outcome = self.send(directory / row["name"], expected=row["sha256"], width=width)
                except (TransferError, OSError, RuntimeError, LookupError, ValueError, sqlite3.Error) as error:
                    # An already sent part may be unconfirmed. Count only known bytes.
                    row.update(state="unknown", detail=str(error))
                    stopped = True
                    continue
                sent += outcome["payload_bytes"]
                row.update(outcome)
                stopped = outcome["state"] in ("unknown", "storage_error")
        outcomes = {row["state"] for row in preview}
        result = "review" if outcomes - {"unchanged", "saved", "new"} else "ok"
        if outcomes & {"unknown", "storage_error"}:
            result = "unknown"
        return {"mode": "apply" if apply else "preview", "files": preview, "payload_bytes": sent,
                "state": result, "plan_sha256": plan}


def selection(directory, identity, rules):
    """Take a deterministic, bounded local inventory before probing the selected peer."""
    require(directory_id(directory) == identity, "directory_changed")
    paths = []
    for path in directory.iterdir():
        if not path.name.startswith(".") and accept_rules.decide(rules, {"name": path.name})[0]:
            paths.append(path)
            require(len(paths) <= 32, "selection_limit")
    counts = Counter(key_name(p.name) for p in paths)
    rows = []
    for path in sorted(paths, key=lambda p: p.name):
        require(directory_id(directory) == identity, "directory_changed")
        row = {"name": path.name}
        rows.append(row)
        try:
            data = snapshot(path)
        except Refusal as error:
            row["state"] = "too_large" if str(error) == "too_large" else "conflict"
            continue
        row.update(size=len(data), sha256=digest(data))
        if counts[key_name(path.name)] > 1:
            row["state"] = "conflict"
    return rows

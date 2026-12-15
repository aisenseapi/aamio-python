"""One Files worker runs inside the owner of one bound transport, with explicit release."""
from collections import deque
import json
import sqlite3
import time
import uuid

from ..transfer import CarriedLink, TransferError

from .protocol import ID, Refusal, require

REQUESTS = {"open", "offer", "part", "probe", "status", "resume", "finish"}


def request(kind, body):
    return {"v": 2, "kind": kind, "token": uuid.uuid4().hex, "body": body}


def extract(entry, peer):
    if (entry.get("verified") is not True or entry.get("encrypted") is not True
            or entry.get("signed") is not True or entry.get("from_key") != peer
            or entry.get("replay") or entry.get("replay_unknown")):
        return None
    body = entry.get("body")
    data = body.get("data") if isinstance(body, dict) else None
    f = data.get("files") if isinstance(data, dict) else None
    if (not isinstance(f, dict) or set(f) != {"v", "kind", "token", "body"}
            or type(f["v"]) is not int or f["v"] != 2 or not isinstance(f["body"], dict)
            or not isinstance(f["kind"], str) or not isinstance(f["token"], str)
            or not ID.fullmatch(f["token"])):
        return None
    return f


def message_size(frame):
    # Include the largest optional "seen" field in the 0.7.10 carried body.
    body = {"from": "0" * 8, "text": "aamio-files " + frame["kind"],
            "data": {"files": frame}, "seen": "0" * 64}
    return len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf8"))


class Route:
    def __init__(self, runtime, peer, timeout, budget=600):
        require(runtime._bound_partner(peer["key"]) is not None, "transport_required")
        self.link = CarriedLink(runtime, peer, timeout)
        self.own = runtime.whoami()["key"]
        self.peer = peer["key"]
        self.timeout = timeout
        self.budget = budget
        self.limits = self.link.limits(0)
        require(self.limits["sealed"], "sealed_required")
        self.recent = deque()
        self.lease = None
        self.preflight(request("reply", {"state": "saved", "id": "f" * 32,
                                         "sha256": "f" * 64, "manifest": "f" * 64}))

    def preflight(self, frame):
        size = message_size(frame)
        require(size <= self.limits["max_content"], "message_too_large")
        return self.link.limits(size)["least"]

    def check_plan(self, item, packet):
        # Count both control directions, including the largest possible saved receipt.
        reply = request("reply", {"state": "saved", "id": item["id"], "sha256": item["sha256"],
                                  "manifest": "f" * 64})
        placeholder = "0" * 32
        seconds = self.preflight(request("offer", dict(item, lease=placeholder)))
        seconds += self.preflight(reply) * (1 + item["count"])
        seconds += self.preflight(request("open", {})) + self.preflight(request("finish", {"lease": placeholder}))
        seconds += self.preflight(request("reply", {"state": "opened", "lease": placeholder}))
        if packet:
            seconds += item["count"] * self.preflight(request("part", dict(packet, lease=placeholder)))
        require(seconds <= self.budget, "airtime_budget")

    def send(self, frame):
        self.preflight(frame)
        size = message_size(frame) + 512
        # Leave room under the 60-message / 256 KiB per minute carry limits.
        while self.recent:
            oldest = self.recent[0][0]
            delay = oldest + 61 - time.monotonic()
            if delay <= 0:
                self.recent.popleft()
            elif len(self.recent) < 48 and size + sum(s for _, s in self.recent) <= 220 * 1024:
                break
            else:
                if delay >= self.timeout:
                    raise TransferError("Local carry pacing exceeds --timeout. Use at least 65 seconds on both ends.")
                time.sleep(delay)
        self.link.send(frame)
        self.recent.append((time.monotonic(), size))

    def next(self, kinds, token=None):
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            self.link.watch()
            for entry in self.link.service.entries():
                frame = extract(entry, self.peer)
                if frame and frame["kind"] in kinds and (token is None or frame["token"] == token):
                    return frame, entry["mark"]
            time.sleep(0.04)
        raise TransferError("No Files v2 response before timeout")

    def call(self, kind, body):
        if self.lease is None:
            reply = self._exchange("open", {})
            lease = reply.get("lease")
            require(reply.get("state") == "opened" and isinstance(lease, str) and ID.fullmatch(lease),
                    "receiver_session_required")
            self.lease = lease
        return self._exchange(kind, dict(body, lease=self.lease))

    def _exchange(self, kind, body):
        frame = request(kind, body)
        self.send(frame)
        response, mark = self.next({"reply"}, frame["token"])
        self.link.service.taken([mark])
        return response["body"]

    def reply(self, token, body):
        self.send({"v": 2, "kind": "reply", "token": token, "body": body})

    def finish(self):
        if self.lease is None:
            return
        self.send(request("finish", {"lease": self.lease}))
        self.link.service.drain()

    def serve(self, receiver):
        handled = 0
        # The carried outbox may survive its process. A prior invocation cannot
        # predict the current receiver nonce, even for a delayed final part or finish.
        lease = uuid.uuid4().hex
        while True:
            frame, mark = self.next(REQUESTS)
            body = dict(frame["body"])
            if frame["kind"] == "open" and not body:
                self.link.service.taken([mark])
                self.reply(frame["token"], {"state": "opened", "lease": lease})
                continue
            if body.pop("lease", None) != lease:
                self.link.service.taken([mark])
                continue
            if frame["kind"] == "finish":
                self.link.service.taken([mark])
                self.link.service.drain()
                return {"state": "closed", "requests": handled}
            try:
                result = receiver.handle(frame["kind"], body)
            except Refusal as error:
                result = {"state": str(error)}
            except (OSError, sqlite3.Error, ValueError):
                # No new part has been acknowledged at application level. Sender can query again.
                result = {"state": "storage_error"}
            # Success is released only after the store transaction has committed.
            # A negative response consumes no part. A sender can request the missing index again.
            self.link.service.taken([mark])
            self.reply(frame["token"], result)
            handled += 1

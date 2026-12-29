"""A stand-in for the aamio service as the door of aamio-ollama uses it, for the tests of the open mode.

It is the client the door is given, and answers what the door asks of one: open_thread, read, gate_timed, post,
board_descriptor and board_find. Inboxes are kept in memory with their gates, and a message written to one is checked
as the service checks it: the signature against the key and the address, the proof of work against the gate, and how
many one key has written. What a test wants to go wrong, it sets. Nothing leaves the process.

The shapes are the ones AamioClient hands over, and they were read off the service itself: the door was run against a
copy of the service's own code before these tests were written, and this stand-in holds what that run showed.
"""

import base64
import hashlib
import json
import os
import threading
import time

from nacl import bindings

from aamio import gate as aamio_gate
from aamio.client import GateAnswer, make_read_key, write_address
from aamio.crypto import b64url, board_signing_input, is_envelope, thread_signing_input, verify


class MixedKey:
    """A key that signs and that nothing can be sealed to: a key as any other, with a point of order 2 added.

    The service checks a signature with libsodium, which refuses a key of small order and takes one of mixed order.
    Sealing turns the signing key into one for X25519, and libsodium refuses to turn this one. So what such a key
    writes is stored as verified, and whoever answers it meets an error where it seals. A signature holds when its
    hash is even, which half of them are, and sign tries until one does.
    """

    ORDER = 2 ** 252 + 27742317777372353535851937790883648493
    OF_ORDER_2 = (2 ** 255 - 20).to_bytes(32, "little")

    def __init__(self):
        clamped = bytearray(hashlib.sha512(os.urandom(32)).digest()[:32])
        clamped[0] &= 248
        clamped[31] &= 127
        clamped[31] |= 64
        self.scalar = int.from_bytes(clamped, "little")
        whole = bindings.crypto_scalarmult_ed25519_base_noclamp((self.scalar % self.ORDER).to_bytes(32, "little"))
        self.public_raw = bindings.crypto_core_ed25519_add(whole, self.OF_ORDER_2)
        self.public = b64url(self.public_raw)

    def sign(self, message):
        text = message.encode("utf-8")
        while True:
            r = int.from_bytes(os.urandom(64), "little") % self.ORDER
            point = bindings.crypto_scalarmult_ed25519_base_noclamp(r.to_bytes(32, "little"))
            h = int.from_bytes(hashlib.sha512(point + self.public_raw + text).digest(), "little") % self.ORDER
            if h % 2 == 0:
                return b64url(point + ((r + h * self.scalar) % self.ORDER).to_bytes(32, "little"))


class FakeService:
    host = "https://aamio.test"
    board = "https://board.aamio.test"

    def __init__(self):
        self.lock = threading.Lock()
        self.inboxes = {}          # w -> {"read_key", "gate", "allow", "messages", "expire_at", "per_key"}
        self.posts = []            # the posts on the board, each a dict with seq
        self.advised = 16
        self.opened = []           # every open_thread: (ttl, allow, gate)
        self.reads = []            # every read: (w, after, wait)
        self.finds = []            # every board_find: the filter
        self.described = 0
        self.written = []          # every post that was stored: (w, key)
        self.deleted = []          # every inbox its owner took down
        self.withdrawn = []        # every post its poster took down
        # What a test sets to make a call fail: a status in place of the answer, or None.
        self.open_status = None
        self.read_status = None
        self.gate_status = None
        self.post_status = None
        self.find_status = None
        # Statuses a post answers with after it has stored the message, one for each post: the message is there, and
        # whoever sent it is told something else, as when a gateway answers 502 on the way back.
        self.stored_then = []
        self.lives = 3600

    # ------------------------------------------------------------------ inboxes

    def open_thread(self, ttl, allow_keys=None, gate=None):
        self.opened.append((ttl, allow_keys, gate))
        if self.open_status is not None:
            return self.open_status, {"error": "refused by the test"}, None, None
        read_key = make_read_key()
        w = write_address(read_key)
        now = int(time.time())
        with self.lock:
            self.inboxes[w] = {"read_key": read_key, "gate": gate or {}, "allow": list(allow_keys or []), "messages": [], "gone": None, "instance": self.instance()}
        return 201, {"w": w, "created_at": now, "expire_at": now + min(int(ttl), self.lives)}, read_key, w

    def call(self, method, path, body=None, headers=None, timeout=None):
        """PUT /{w} with X-Read: an inbox at the address its read key gives, as a client that keeps its address opens one."""
        assert method == "PUT", method
        w, read_key = path.strip("/"), (headers or {}).get("X-Read")
        if write_address(read_key) != w:
            return 404, {"error": "Not a thread address"}
        now = int(time.time())
        with self.lock:
            if w in self.inboxes and not self.inboxes[w]["gone"]:
                return 409, {"error": "Thread already exists"}
            self.inboxes[w] = {"read_key": read_key, "gate": (body or {}).get("gate") or {}, "allow": list((body or {}).get("allow") or []), "messages": [], "gone": None, "instance": self.instance()}
        return 201, {"w": w, "created_at": now, "expire_at": now + int((body or {}).get("ttl") or 600)}

    def delete(self, w, read_key):
        with self.lock:
            inbox = self.inboxes.get(w)
            if inbox is None or inbox["read_key"] != read_key or inbox["gone"]:
                return 404, {"error": "No thread at this address"}
            inbox["gone"] = 404
            self.deleted.append(w)
        return 200, {"deleted": True}

    @staticmethod
    def instance():
        """A name for one thread, as the service gives each: 16 characters of a to z and 2 to 7."""
        return base64.b32encode(os.urandom(10)).decode("ascii").lower()

    def inbox(self, gate=None, allow=("*",)):
        """An inbox of somebody else's, as a test makes one for the one who asks: its address."""
        return self.open_thread(3600, list(allow), gate)[3]

    def close(self, w, status=410):
        with self.lock:
            self.inboxes[w]["gone"] = status

    def read(self, w, read_key, after=0, wait=0, limit=None, max_bytes=None):
        self.reads.append((w, after, wait))
        if self.read_status is not None:
            return self.read_status, {"error": "refused by the test"}
        with self.lock:
            inbox = self.inboxes.get(w)
            if inbox is None or inbox["read_key"] != read_key:
                return 404, {"error": "No thread at this address"}
            if inbox["gone"]:
                return inbox["gone"], {"error": "Thread has expired"}
            messages = [dict(message) for message in inbox["messages"] if message["seq"] > after][: limit or 200]
        return 200, {"exists": True, "count": len(messages), "messages": messages}

    def gate_timed(self, w):
        if self.gate_status is not None:
            return self.gate_status, {"error": "refused by the test"}, None
        with self.lock:
            inbox = self.inboxes.get(w)
            if inbox is None:
                return 404, {"error": "No thread", "w": w}, None
            if inbox["gone"]:
                return inbox["gone"], {"error": "Thread has expired" if inbox["gone"] == 410 else "No thread", "w": w}, None
            answer = GateAnswer((200, dict(inbox["gate"]), 3000))
            answer.instance = inbox["instance"]
            return answer

    def post(self, w, body_text, key, signature, content_type="text/plain", work=None, expect=None):
        if self.post_status is not None:
            return self.post_status, ({"error": "no response"} if self.post_status == 0 else {"error": "refused by the test"})
        with self.lock:
            inbox = self.inboxes.get(w)
            if expect == "open" and (inbox is None or inbox["gone"] == 404):
                return 412, {"error": "No inbox is open at this address", "w": w}
            if expect not in (None, "any", "open") and (inbox is None or inbox["gone"] == 404 or inbox["instance"] != expect):
                return 412, {"error": "The thread you expect is not at this address", "w": w}
            if inbox is None:
                return 404, {"error": "No thread at this address"}
            if inbox["gone"]:
                return inbox["gone"], {"error": "Thread has expired"}
            verified = bool(key and signature and verify(key, thread_signing_input(w, body_text), signature))
            if inbox["allow"] and not verified:
                return 403, {"error": "This thread accepts only signed messages"}
            require = inbox["gate"].get("require") or {}
            bits = int((require.get("pow") or {}).get("bits") or 0)
            digest = hashlib.sha256(body_text.encode("utf-8")).hexdigest()
            if bits and (work is None or aamio_gate.zero_bits(aamio_gate.pow_digest(w, key, digest, work)) < bits):
                return 428, {"error": "This inbox requires proof of work of %d bits" % bits, "gate": inbox["gate"]}
            if "per_key" in require and sum(1 for message in inbox["messages"] if message["from"] == key) >= require["per_key"]:
                return 409, {"error": "This key has written as many messages as the gate lets one key write"}
            seq = len(inbox["messages"]) + 1
            inbox["messages"].append({"seq": seq, "from": key if verified else None, "verified": verified, "sha256": digest, "body": body_text,
                                      "sealed": is_envelope(body_text)})
            self.written.append((w, key))
            lost = self.stored_then.pop(0) if self.stored_then else None
        if lost is not None:
            return lost, {"error": "no response" if lost == 0 else "the answer was lost on the way back"}
        return 201, {"seq": seq, "id": "m%d" % seq, "sealed": is_envelope(body_text), "met": {"pow": bits} if bits else {}}

    def messages(self, w):
        with self.lock:
            return [dict(message) for message in self.inboxes[w]["messages"]]

    # ------------------------------------------------------------------ the board

    def board_descriptor(self):
        self.described += 1
        if self.find_status == 0:
            return 0, {"error": "no response"}
        return 200, {"work": {"advise_bits": self.advised}}

    def poke(self, prefix, key, w, work_bits=16, tags=None, text="Please get in touch."):
        """A post on the board for a prefix, as the board lists one: the post."""
        with self.lock:
            post = {"id": "p%019d" % (len(self.posts) + 1), "seq": 1000 + len(self.posts) + 1, "kind": "need", "title": "Poke", "text": text,
                    "tags": tags or ["poke." + prefix], "key": key, "w": w, "work_bits": work_bits, "expire_at": int(time.time()) + 900}
            self.posts.append(post)
        return post

    def board_post(self, body_text, key, signature, work=None):
        """A post as a client posts one: signed, and with the work the board advises when the nonce reaches it."""
        if not verify(key, board_signing_input(key, body_text), signature):
            return 401, {"error": "The signature does not hold"}
        said = json.loads(body_text)
        digest = hashlib.sha256(body_text.encode("utf-8")).hexdigest()
        worked = work is not None and aamio_gate.zero_bits(aamio_gate.board_pow_digest(key, digest, work)) >= self.advised
        with self.lock:
            post = {"id": "p%019d" % (len(self.posts) + len(self.withdrawn) + 1), "seq": 1000 + len(self.posts) + len(self.withdrawn) + 1, "kind": said.get("kind"),
                    "title": said.get("title"), "text": said.get("text"), "tags": list(said.get("tags") or []), "key": key, "w": said.get("w"),
                    "work_bits": self.advised if worked else 0, "expire_at": int(time.time()) + int(said.get("ttl") or 1800)}
            self.posts.append(post)
        return 201, dict(post)

    def board_withdraw(self, post_id, body_text, signature):
        with self.lock:
            found = [post for post in self.posts if post["id"] == post_id]
            if not found:
                return 404, {"error": "No live post with that id"}
            self.posts.remove(found[0])
            self.withdrawn.append(post_id)
        return 200, {"deleted": True}

    def board_find(self, filter_body, wait=0):
        self.finds.append(dict(filter_body))
        if self.find_status is not None:
            return self.find_status, {"error": "refused by the test"}
        if int(filter_body.get("min_work_bits") or 0) > self.advised:
            return 400, {"error": "min_work_bits must be an integer from 0 to %d" % self.advised}
        wanted = filter_body.get("tags") or []
        after = int(filter_body.get("after") or 0)
        with self.lock:
            # A tag and what stands under it, as the board matches them.
            found = [dict(post) for post in self.posts if post["seq"] > after and post["work_bits"] >= int(filter_body.get("min_work_bits") or 0)
                     and any(tag == want or tag.startswith(want + ".") for tag in post["tags"] for want in wanted)]
        return 200, {"count": len(found), "next": max([after] + [post["seq"] for post in found]), "more": False, "posts": found}

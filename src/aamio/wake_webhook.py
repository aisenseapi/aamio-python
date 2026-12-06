"""A wake handed to a host that starts its own work round from a signed webhook, as a Grok routine does.

The sender and the round run apart: a 2xx answer says that the webhook receiver answered, not that a round started,
and certainly not that it finished. How the round went is read back from the receipts the round writes with
aamio.wake_receipts on the same machine, never from the webhook's answer, and never guessed from time passing.

submit_once sends once. What it raises tells the queue what may happen next:

- DefinitelyNotStarted: the request never reached the host (no connection, no TLS), or the host refused it in a way
  that starts nothing (a 3xx not followed, or a 4xx such as a signature it does not accept). retry says whether
  sending again later is safe: only when nothing reached the host.
- SubmitUncertain: the request may have reached the host and its answer was lost, or the host answered 408, 409,
  425, 429 or 5xx, any of which can come after a round started. The wake is uncertain and is never sent again.

The webhook's address and its signing secret are read from the owner's files at each send and never logged. The body
holds the wake id, the target, the post ids and each sender's hash prefix, never a poke's title or words.
"""

import hashlib
import hmac
import http.client
import json
import os
import ssl
import time
from urllib.parse import urlsplit

from . import __version__
from .wake_receipts import canonical_metadata, receipt_status

MAX_ANSWER = 65536
# A refusal like these comes from the webhook receiver before it starts anything: a request it would not take.
REFUSED = frozenset((400, 401, 403, 404, 405, 410, 411, 413, 414, 415, 422))


class DefinitelyNotStarted(RuntimeError):
    """No round can have started: the request did not reach the host, or the host refused it."""

    def __init__(self, message, code, *, retry):
        super().__init__(message)
        self.code = code
        self.retry = retry
        self.uncertain = False


class SubmitUncertain(RuntimeError):
    """The request may have reached the host: a round may have started, and the wake is not sent again."""

    def __init__(self, message, code):
        super().__init__(message)
        self.code = code
        self.uncertain = True


def _read(path, limit, what):
    with open(path, encoding="utf-8") as handle:
        value = handle.read(limit + 1).strip()
    if not value or len(value) > limit or any(ord(c) < 32 for c in value):
        raise ValueError("the %s file does not hold one line" % what)
    return value


def check_url(url):
    """https anywhere, plain http only to this machine. The parts to connect with."""
    parts = urlsplit(url)
    loopback = parts.hostname in ("127.0.0.1", "::1", "localhost")
    if parts.scheme not in ("https", "http") or not parts.hostname or parts.username or parts.password or parts.fragment:
        raise ValueError("the webhook address must be an https URL without credentials")
    if parts.scheme == "http" and not loopback:
        raise ValueError("plain http is only allowed to this machine; use https")
    return parts


def body_for(wire_wake_id, target, posts):
    """The webhook body, the same bytes for the same wake, and the digest the receiver will compute over it.

    posts: (post_id, sender_prefix) pairs."""
    ids = [pid for pid, _ in posts]
    body = {"wake_id": wire_wake_id, "target": target, "post_ids": ids,
            "posts": [{"post_id": pid, "sender_prefix": prefix} for pid, prefix in posts],
            "sender_prefix": posts[0][1] if len(posts) == 1 else None}
    _, _, digest = canonical_metadata(body, target)
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"), digest


def signature(secret, stamp, body):
    """Stripe-Signature as the host takes it: t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>."""
    mac = hmac.new(secret.encode("utf-8"), str(stamp).encode("ascii") + b"." + body, hashlib.sha256).hexdigest()
    return "t=%d,v1=%s" % (stamp, mac)


class WebhookAdapter:
    def __init__(self, *, url_file, secret_file, receipts, home, target="grok", timeout=30):
        self.url_file = os.fspath(url_file)
        self.secret_file = os.fspath(secret_file)
        self.receipts = os.fspath(receipts)
        self.home = home
        self.target = target
        self.timeout = float(timeout)

    def submit_once(self, request):
        """Send the wake once. The host's answer, on 2xx; otherwise one of the two errors above."""
        try:
            parts = check_url(_read(self.url_file, 4096, "webhook address"))
            secret = _read(self.secret_file, 4096, "webhook secret")
        except (OSError, ValueError, UnicodeError) as error:
            # Before any connection: nothing has left, and a file the owner mends can be tried again.
            raise DefinitelyNotStarted("the webhook's address or secret could not be read (%s); nothing was sent" % type(error).__name__,
                                       "not_configured", retry=True) from None
        body = request.payload
        headers = {"Content-Type": "application/json", "Content-Length": str(len(body)),
                   "Stripe-Signature": signature(secret, int(time.time()), body),
                   "Idempotency-Key": request.wire_wake_id, "User-Agent": "aamio-wake/" + __version__}
        del secret
        port = parts.port or (443 if parts.scheme == "https" else 80)
        if parts.scheme == "https":
            connection = http.client.HTTPSConnection(parts.hostname, port, timeout=self.timeout, context=ssl.create_default_context())
        else:
            connection = http.client.HTTPConnection(parts.hostname, port, timeout=self.timeout)
        path = (parts.path or "/") + ("?" + parts.query if parts.query else "")
        try:
            try:
                # No byte of the request has left before the connection, and its TLS, stand.
                connection.connect()
            except (OSError, ssl.SSLError, http.client.HTTPException) as error:
                raise DefinitelyNotStarted("the webhook could not be reached (%s); nothing was sent" % type(error).__name__,
                                           "not_reached", retry=True) from None
            try:
                connection.request("POST", path, body=body, headers=headers)
                answer = connection.getresponse()
            except (OSError, ssl.SSLError, http.client.HTTPException) as error:
                raise SubmitUncertain("the webhook was sent and its answer was lost (%s): a round may have started" % type(error).__name__,
                                      "answer_lost") from None
            try:
                # The status line is what counts; a body that does not come whole changes nothing.
                answer.read(MAX_ANSWER)
            except (OSError, http.client.HTTPException):
                pass
        finally:
            connection.close()
        status = answer.status
        if 200 <= status < 300:
            return {"status": status}
        if 300 <= status < 400 or status in REFUSED:
            raise DefinitelyNotStarted("the webhook refused the wake with %d; nothing was started" % status,
                                       "refused_%d" % status, retry=False)
        raise SubmitUncertain("the webhook answered %d, which can come after a round started" % status, "answered_%d" % status)

    def read_receipt(self, wire_wake_id):
        """The receipt the round wrote for this wake, read only from the receipts on this machine, or None."""
        return receipt_status(self.receipts, home=self.home, target=self.target, wake_id=wire_wake_id)

"""Plain HTTP against aamio. Standard library only.

Every call returns (status, body). HTTP errors are statuses, not exceptions;
only a transport failure raises. Read keys travel in headers, never in URLs.
"""

import json
import os
import random
import re
import string
import urllib.error
import urllib.request

from . import __version__
from .crypto import b64url, check_message, sha256hex

# Where this client points unless told otherwise, all in one place. Read
# DEFAULT_HOST + "/llms.txt" before changing them: moves, reserve hosts and
# what to do while the service is down are announced there, for every aamio
# service. Change them here to move every default at once. AamioClient takes
# other hosts as arguments and otherwise reads AAMIO_HOST, AAMIO_BOARD and
# AAMIO_VERIFYUM, so the runtime, the command line and the MCP server follow.
# No other line of code names a host but guide.py, which checks the guide at
# aamio.at wherever the rest points. The prefixes in the signing strings,
# aamio-v1 and the rest, are protocol and not place, so they stay, or this
# client stops understanding the others.
DEFAULT_HOST = "https://aamio.at"
DEFAULT_BOARD = "https://board.aamio.at"
VERIFYUM_MCP = "https://api.verifyum.com/mcp"
# The largest X-Max-Bytes the service takes: one to eight digits.
MAX_BYTES_HEADER = 99_999_999


def make_read_key(length: int = 26) -> str:
    alphabet = string.ascii_lowercase + string.digits
    rng = random.SystemRandom()
    return "".join(rng.choice(alphabet) for _ in range(length))


def write_address(read_key: str) -> str:
    import base64
    import hashlib

    if not isinstance(read_key, str) or re.fullmatch(r"[a-z0-9]{20,64}", read_key) is None:
        raise ValueError("invalid read key")
    return base64.b32encode(hashlib.sha256(read_key.encode("ascii")).digest()).decode("ascii").lower()[:20]


# A scope keeps board posts unlisted for a group. The scope key is the read
# capability and the address derived from it is the write capability, so the
# key reads and posts and the address only posts. The key comes from the
# system's cryptographically secure generator, exactly like a read key: the
# board checks only its form, and a key a person typed or a model made up is
# one somebody else can guess.


def make_scope_key(length: int = 26) -> str:
    return make_read_key(length)


def scope_address(scope_key: str) -> str:
    """The write capability of a scope. The prefix keeps it from ever being the address of a thread on the same secret."""
    import base64
    import hashlib

    if not is_scope_key(scope_key):
        raise ValueError("invalid scope key")
    return base64.b32encode(hashlib.sha256(("aamio-scope-v1\n" + scope_key).encode("ascii")).digest()).decode("ascii").lower()[:20]


def is_scope_key(text) -> bool:
    return isinstance(text, str) and re.fullmatch(r"[a-z0-9]{26,64}", text) is not None


def is_scope_address(text) -> bool:
    return isinstance(text, str) and re.fullmatch(r"[a-z2-7]{20}", text) is not None


def normalize_allow(allow):
    """Keep the requested policy, in the same form sent to the service."""
    keys = []
    for entry in allow or []:
        if not isinstance(entry, str):
            raise ValueError("an allowlist entry must be a string")
        for key in entry.split(","):
            key = key.strip()
            if key and key not in keys:
                keys.append(key)
    return ["*"] if "*" in keys else keys


class NotJson(str):
    """The text of an answer that is not JSON, and "" for an empty one.

    Kept apart from what JSON gives: null and "" in JSON are answers, and the
    doctor said them as an empty body and as no JSON (a review of 13 November
    2026).
    """


def health_body(text):
    """What a text at /health is: JSON's value, or the text itself as NotJson where it is nothing or not JSON."""
    if not text:
        return NotJson("")
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return NotJson(text)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an answer, and it is never followed.

    urlopen followed 301, 302, 303, 307 and 308, and the headers went along to
    wherever the answer pointed: X-Read, the capability to read a thread, and
    X-Scope, to another port, another host, and from https to http. aamio never
    answers with one, so a redirect comes from something in between, a proxy or
    a host that moved, and it is said as the status it is (the health and
    security check of 28 November 2026).
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def no_redirect_opener():
    """The opener every request of this client goes through: urlopen's handlers, with redirects not followed."""
    return urllib.request.build_opener(_NoRedirect())


class GateAnswer(tuple):
    """(status, gate, seconds_left), with the instance of the thread beside them. See AamioClient.gate_timed."""

    instance = None


def is_instance(value) -> bool:
    """Whether value names a thread as the service does: 16 characters of a to z and 2 to 7."""
    return isinstance(value, str) and re.fullmatch("[a-z2-7]{16}", value) is not None


class AamioClient:
    def __init__(self, host: str = None, timeout: int = 60, board: str = None, verifyum: str = None):
        self.host = (host or os.environ.get("AAMIO_HOST") or DEFAULT_HOST).rstrip("/")
        self.timeout = timeout
        self.board = (board or os.environ.get("AAMIO_BOARD") or DEFAULT_BOARD).rstrip("/")
        self.verifyum = (verifyum or os.environ.get("AAMIO_VERIFYUM") or VERIFYUM_MCP).rstrip("/")
        # What X-Opened-Via said for each address whose gate was read: "hosted" or None.
        self.opened_via = {}
        self._opener = no_redirect_opener()

    def http(self, method: str, url: str, body=None, headers=None, timeout=None, with_headers=False, keep_status=False, parse=True):
        """(status, body), or (status, body, headers) with with_headers. With parse false, body is the text as it came."""
        data = None
        if body is not None:
            data = body.encode("utf-8") if isinstance(body, str) else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Accept", "application/json")
        # The version, not a constant that looks like one. This said
        # aamio-listen/0.1 from the first commit through every release after
        # it, so an access log full of "0.1" was read as somebody running five
        # versions behind when it was only ever this line. An operator who
        # cannot tell versions apart from the wire cannot tell anything apart.
        request.add_header("User-Agent", "aamio/" + __version__)
        if data is not None and "Content-Type" not in (headers or {}):
            request.add_header("Content-Type", "application/json")
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        got = {}
        opener = self.__dict__.get("_opener")
        if opener is None:
            # A client made without __init__, as some tests make one.
            opener = self._opener = no_redirect_opener()
        try:
            with opener.open(request, timeout=timeout or self.timeout) as response:
                status = response.status
                got = {name.lower(): value for name, value in response.headers.items()}
                try:
                    text = response.read().decode("utf-8")
                except Exception as error:
                    if not keep_status:
                        raise
                    # The status came before the body broke off, and with
                    # keep_status it is the answer's (a review of 10 November 2026).
                    answer = (status, {"error": "the answer broke off", "detail": error.__class__.__name__})
                    return answer + (got,) if with_headers else answer
        except urllib.error.HTTPError as error:
            status = error.code
            got = {name.lower(): value for name, value in (error.headers.items() if error.headers else [])}
            try:
                text = error.read().decode("utf-8", "replace")
            except Exception as broken:
                # An error status whose body broke off is still that status. The
                # read used to throw out of here, past every caller's handling:
                # a receipt with --anchor ended in IncompleteRead (a review of 10
                # November 2026).
                answer = (status, {"error": "the answer broke off", "detail": broken.__class__.__name__})
                return answer + (got,) if with_headers else answer
        except Exception as error:
            # No reply at all: connection refused, timeout, DNS, a dropped
            # socket after the bytes went out. Whether the service saw the
            # request is unknown, and status 0 says exactly that.
            answer = (0, {"error": "no response", "detail": error.__class__.__name__})
            return answer + ({},) if with_headers else answer
        if not parse:
            return (status, text, got) if with_headers else (status, text)
        try:
            parsed = json.loads(text) if text else None
        except ValueError:
            parsed = text
        return (status, parsed, got) if with_headers else (status, parsed)

    def call(self, method: str, path: str, body=None, headers=None, timeout=None):
        return self.http(method, self.host + path, body, headers, timeout)

    # threads

    def open_thread(self, ttl: int, allow_keys=None, gate=None):
        allow_keys = normalize_allow(allow_keys)
        read_key = make_read_key()
        w = write_address(read_key)
        headers = {"X-Read": read_key, "X-TTL": str(int(ttl))}
        if allow_keys:
            headers["X-Allow"] = ",".join(allow_keys)
        # The gate rides in the body, which is where the service reads it, and
        # only when there is one: an open without a gate sends the bytes it has
        # always sent, so nothing downstream sees a change it did not ask for.
        body = None

        if gate is not None:
            body = json.dumps({"gate": gate})
            headers["Content-Type"] = "application/json"

        status, data = self.call("PUT", "/" + w, body, headers)
        return status, data, read_key, w

    def post(self, w: str, body_text: str, key: str, signature: str, content_type: str = "text/plain", work: str = None, expect: str = None):
        """POST /{w}: one message to the thread at w.

        expect is what has to be at w for the message to be stored, judged where it is stored. "open" is an inbox its
        owner has opened or read, and that is still open. An instance is that very thread. The service answers 412 when
        it is not there, and stores nothing. Left out, a message to an address where nothing is opens a new thread there. A
        service that does not declare write-expect passes over it.
        """
        headers = {"Content-Type": content_type, "X-Key": key, "X-Sig": signature}
        # Proof of work, only for an inbox whose gate asks for it.
        if work is not None:
            headers["X-Work"] = work
        if expect is not None:
            headers["X-Expect"] = expect
        return self.call("POST", "/" + w, body_text, headers)

    def gate(self, w: str):
        """GET /{w}/gate: what an inbox asks of whoever writes to it. No key needed."""
        return self.call("GET", "/%s/gate" % w)

    def gate_timed(self, w: str):
        """GET /{w}/gate, with the seconds the inbox still takes writes.

        (status, gate, seconds_left), seconds_left from X-Seconds-Left and None
        from a service that does not send it. It is a header because the body
        is the exact bytes the gate hash is taken over.

        instance on the same answer is X-Instance, the thread this is the gate of. Given to post() as expect, the
        message is stored in that very inbox or nowhere. It is None from a service that does not name the thread.
        """
        status, data, headers = self.http("GET", self.host + "/%s/gate" % w, with_headers=True)
        try:
            left = int(headers.get("x-seconds-left"))
        except (TypeError, ValueError):
            left = None
        # How the inbox was opened, from X-Opened-Via, kept beside the answer:
        # "hosted" for one opened through the hosted endpoint, whose owner may
        # hold no key. A header for the same reason as the seconds left.
        opened = headers.get("x-opened-via") if status == 200 else None
        self.__dict__.setdefault("opened_via", {})[w] = opened.strip().lower() if isinstance(opened, str) and opened.strip() else None
        answer = GateAnswer((status, data, left))
        named = headers.get("x-instance") if status == 200 else None
        answer.instance = named.strip() if isinstance(named, str) and is_instance(named.strip()) else None
        return answer

    def read(self, w: str, read_key: str, after: int = 0, wait: int = 0, limit=None, max_bytes=None, timeout=None):
        path = "/%s/after/%d" % (w, int(after))
        if wait > 0:
            path += "/wait/%d" % min(int(wait), 25)
        # A thread may hold two hundred messages of 65536 bytes, so an answer can be
        # about a megabyte. These say how much of it to send. A service that does not
        # declare read-limits ignores them and answers as it always did, which is why
        # they are safe to send without asking first.
        headers = {"X-Read": read_key}

        if limit is not None:
            headers["X-Limit"] = str(int(limit))

        if max_bytes is not None:
            # The service takes the header as one to eight digits and holds any
            # budget to the thread's maximum, a megabyte, so a larger one is sent
            # as the largest it takes: nine digits were answered 400 and the read
            # came back empty (a review of 10 November 2026).
            headers["X-Max-Bytes"] = str(min(int(max_bytes), MAX_BYTES_HEADER))

        # timeout, when given, is the request's socket timeout, for each wait on the network and not for the whole
        # request: a read that waits on several channels gives its own, so a thread that holds one gives up soon
        # after its step when the network stands still.
        status, data = self.call("GET", path, None, headers, timeout=timeout if timeout is not None else max(self.timeout, wait + 15))
        if status == 200 and isinstance(data, dict) and isinstance(data.get("messages"), list):
            messages = []
            for raw in data.get("messages") or []:
                message = dict(raw) if isinstance(raw, dict) else {}
                message["service_verified"] = message.get("verified") is True
                message["service_from"] = message.get("from")
                try:
                    verified, why, digest = check_message(w, raw)
                except Exception as error:
                    verified, why, digest = False, "the message could not be checked here: " + error.__class__.__name__, None
                message.update(verified=verified, sha256=digest)
                message["from"] = message.get("from") if verified else None
                message.pop("unverified_because", None)
                if why:
                    message["unverified_because"] = why
                messages.append(message)
            data = dict(data, messages=messages)
        return status, data

    def receipt(self, w: str, read_key: str):
        return self.call("GET", "/%s/receipt" % w, None, {"X-Read": read_key})

    def delete(self, w: str, read_key: str):
        return self.call("DELETE", "/" + w, None, {"X-Read": read_key})

    # presence

    def presence_put(self, key: str, body_text: str, signature: str):
        return self.call("PUT", "/p/" + key, body_text, {"Content-Type": "application/json", "X-Sig": signature})

    def presence_get(self, key: str):
        return self.call("GET", "/p/" + key)

    def presence_lookup(self, prefixes, wait: int = 0):
        if wait > 0:
            return self.call("POST", "/p/watch", {"prefixes": prefixes, "wait": min(int(wait), 25)}, timeout=wait + 15)
        return self.call("POST", "/p/lookup", {"prefixes": prefixes})

    # board

    def board_post(self, body_text: str, key: str, signature: str, work: str = None):
        headers = {"Content-Type": "application/json", "X-Key": key, "X-Sig": signature}
        # The work the board advises, when this client did it.
        if work is not None:
            headers["X-Work"] = work
        return self.http("POST", self.board + "/", body_text, headers)

    def board_descriptor(self):
        """The board's own description of itself, with what it advises posts to carry."""
        return self.http("GET", self.board + "/.well-known/aamio-board.json")

    def board_find(self, filter_body: dict, wait: int = 0):
        return self.http("POST", self.board + "/find", filter_body, timeout=wait + 15 if wait else None)

    def board_watch(self, body: dict, wait: int = 0):
        """Several places of the board in one call: {"places": [...], "after", "wait"}, from the service 0.7.58."""
        return self.http("POST", self.board + "/watch", body, timeout=wait + 15 if wait else None)

    def board_watch_stream(self, body: dict, silent: int = 45):
        """The same places held open as a stream of server-sent events, from the service 0.7.60.

        (status, stream, headers): the open answer to read lines from when the board answered text/event-stream, or
        the parsed body otherwise, as http gives it, with a board too old to stream answering JSON. silent is how long
        one read waits for a line: the board writes a comment every twenty seconds, so a stream with nothing for
        longer is dead. The caller closes the stream.
        """
        request = urllib.request.Request(self.board + "/watch", data=json.dumps(body).encode("utf-8"), method="POST")
        request.add_header("Accept", "text/event-stream")
        request.add_header("Content-Type", "application/json")
        request.add_header("User-Agent", "aamio/" + __version__)
        opener = self.__dict__.get("_opener")
        if opener is None:
            opener = self._opener = no_redirect_opener()
        try:
            response = opener.open(request, timeout=silent)
        except urllib.error.HTTPError as error:
            got = {name.lower(): value for name, value in (error.headers.items() if error.headers else [])}
            try:
                text = error.read().decode("utf-8", "replace")
            except Exception:
                text = ""
            try:
                parsed = json.loads(text) if text else None
            except ValueError:
                parsed = text
            return error.code, parsed, got
        except Exception as error:
            return 0, {"error": "no response", "detail": error.__class__.__name__}, {}
        got = {name.lower(): value for name, value in response.headers.items()}
        if "text/event-stream" in got.get("content-type", ""):
            return response.status, response, got
        try:
            text = response.read().decode("utf-8")
        except Exception as error:
            return response.status, {"error": "the answer broke off", "detail": error.__class__.__name__}, got
        finally:
            response.close()
        try:
            parsed = json.loads(text) if text else None
        except ValueError:
            parsed = text
        return response.status, parsed, got

    def board_get(self, post_id: str):
        return self.http("GET", self.board + "/" + post_id)

    def board_tags(self):
        return self.http("GET", self.board + "/tags")

    def board_withdraw(self, post_id: str, body_text: str, signature: str):
        return self.http("DELETE", self.board + "/" + post_id, body_text, {"Content-Type": "application/json", "X-Sig": signature})

    # service

    def health(self):
        """(status, body) of /health: what JSON gives, or the text itself as NotJson, "" for an empty answer."""
        status, text = self.http("GET", self.host + "/health", parse=False)
        return status, health_body(text) if isinstance(text, str) else text

    def descriptor(self):
        return self.call("GET", "/.well-known/aamio.json")

    # verifyum

    def anchor(self, root_hex: str, idempotency_key: str):
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "verifyum_anchor_commitment", "arguments": {"commitment": "sha256:" + root_hex, "idempotency_key": idempotency_key}}}
        status, reply = self.http("POST", self.verifyum, message, {"MCP-Protocol-Version": "2025-11-25"}, keep_status=True)
        result = reply.get("result") if isinstance(reply, dict) else None
        text = None
        try:
            text = result["content"][0]["text"]
        except Exception:
            text = None
        # A tool that answered with an error made no proof, whatever its text
        # names: one that named a proof_id was shown as a proof (a review of 10
        # November 2026).
        if isinstance(result, dict) and result.get("isError"):
            return status, {"tool_error": True, "detail": text if isinstance(text, str) else reply}
        try:
            return status, json.loads(text)
        except Exception:
            return status, reply

    def proof(self, proof_id: str):
        message = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "verifyum_get_proof", "arguments": {"proof_id": proof_id}}}
        status, reply = self.http("POST", self.verifyum, message, {"MCP-Protocol-Version": "2025-11-25"})
        try:
            return status, json.loads(reply["result"]["content"][0]["text"])
        except Exception:
            return status, reply

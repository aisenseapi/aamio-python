"""Local storage destinations. A peer supplies an opaque object ID, never a host or a path."""
import http.client
import json
import os
import re
import secrets
import time
from urllib.parse import urlsplit

AISENSE = "https://aisenseapi.com/services/v1/storage"
PROVIDERS = ("aisense", "custom", "webdav")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
HEX_ID = re.compile(r"[0-9a-f]{32}")
HASH = re.compile(r"[0-9a-f]{64}")
# One upload, one download or one wait for a synced file takes at most SECONDS, and ends when nothing has moved for IDLE.
# The inboxes set the first: the core renews one with 180 seconds left, so the partner's answer still finds it.
SECONDS = 150
IDLE = 30
# Deleting is the last the program does, after the outcome is told, so a slow store is not waited for longer than this.
DELETING = 15
PART = 64 * 1024


def seconds_for(timeout):
    """The time one of them has with --timeout: five sixths, so the partner, who waits all of it, hears how it went."""
    return max(1, min(SECONDS, timeout * 5 // 6))


class StorageError(ValueError):
    """A diagnostic safe to put in a transfer log."""


def object_id(provider, value):
    pattern = UUID if provider in ("aisense", "custom") else HEX_ID
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise StorageError("The object ID is not valid for the chosen storage.")
    return value


def endpoint(provider):
    if provider == "aisense":
        return AISENSE
    if provider not in PROVIDERS:
        raise StorageError("External storage is off or unknown.")
    base = os.environ.get("AAMIO_STORAGE_URL", "").removesuffix("/")
    # Restrict paths to those that do not need quoting or normalisation. Only the local
    # test fixture can use plain HTTP. No URL from a message or response is used.
    if re.fullmatch(r"https?://[A-Za-z0-9.-]+(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~-]+)*", base):
        url = urlsplit(base)
        try:
            if (url.hostname and (url.scheme == "https" or url.hostname == "127.0.0.1")
                    and url.port != 0 and not set(url.path.split("/")) & {".", ".."}):
                return base
        except ValueError:
            pass
    raise StorageError("Set AAMIO_STORAGE_URL to an HTTPS address without credentials, a query or a fragment.")


def pieces(parts, step):
    """The body a little at a time, with step before each: a timeout holds for one send, and a slow line is not a dead one."""
    for part in parts:
        view = memoryview(part)
        for at in range(0, len(view), PART):
            step()
            yield view[at:at + PART]


class Store:
    def __init__(self, provider, seconds=SECONDS):
        self.provider = provider
        self.seconds = seconds
        self.base = endpoint(provider)
        self.host = urlsplit(self.base).netloc
        # By object, the token that deletes it. For this process alone: never sent to the partner, shown or logged.
        self.tokens = {}
        self.authorization = None
        if provider in ("custom", "webdav"):
            self.authorization = os.environ.get("AAMIO_STORAGE_AUTHORIZATION")
            if self.authorization and not re.fullmatch(r"[ -~]+", self.authorization):
                raise StorageError("AAMIO_STORAGE_AUTHORIZATION is not valid.")

    def request(self, method, suffix, limit, body=None, token=None):
        url = urlsplit(self.base + "/" + suffix)
        headers = {"Accept-Encoding": "identity"}
        parts = (body,)
        seconds = min(self.seconds, DELETING) if token else self.seconds
        if method == "POST" and body is not None:
            # Binary input is a multipart field. Send only a fixed, anonymous filename.
            boundary = "aamio-" + secrets.token_hex(16)
            prefix = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="blob.bin"\r\n'
                      'Content-Type: application/octet-stream\r\n\r\n').encode("ascii")
            suffix_bytes = f"\r\n--{boundary}--\r\n".encode("ascii")
            headers["Content-Type"] = "multipart/form-data; boundary=" + boundary
            parts = (prefix, body, suffix_bytes)
        elif method == "PUT":
            headers["Content-Type"] = "application/octet-stream"
            headers["If-None-Match"] = "*"
        if body is not None:
            headers["Content-Length"] = str(sum(map(len, parts)))
        if token or self.authorization:
            headers["Authorization"] = "Bearer " + token if token else self.authorization
        # Connect directly. Do not forward credentials through redirects or environment proxies.
        conn = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        client = conn(url.hostname, url.port, timeout=min(IDLE, seconds))
        end = time.monotonic() + seconds
        # Which of the two limits the step on the line has. A socket may time out a little before the clock says so.
        whole = seconds <= IDLE

        def within(sock, idle=IDLE):
            """The next step on the line has what is left of the time, and no more than idle of it."""
            nonlocal whole
            left = end - time.monotonic()
            whole = left <= idle
            if left <= 0:
                raise TimeoutError
            sock.settimeout(min(idle, left))

        try:
            client.request(method, url.path, body=None if body is None else pieces(parts, lambda: within(client.sock)), headers=headers)
            # Kept from here: an answer that ends with the connection takes it from the client.
            sock = client.sock
            # The system has taken an upload, and on a slow line much is still on its way: its answer has all the time left.
            within(sock, IDLE if body is None else self.seconds)
            with client.getresponse() as response:
                if response.status not in ((200,) if method == "GET" else (200, 201, 204)):
                    raise StorageError(f"The storage service answered with HTTP {response.status}.")
                length = response.length
                if length is not None and length > limit:
                    raise StorageError("The answer from the storage service is too large.")
                payload = bytearray()
                while len(payload) != length:
                    within(sock)
                    part = response.read1(PART)
                    if not part:
                        if length is not None:
                            raise StorageError("The answer from the storage service is incomplete.")
                        break
                    payload += part
                    if len(payload) > limit:
                        raise StorageError("The answer from the storage service is too large.")
                return bytes(payload)
        except TimeoutError:
            if token:
                raise StorageError(f"The storage service did not answer in {seconds} s.") from None
            if not whole:
                raise StorageError(f"Nothing has come from the storage service for {IDLE} s.") from None
            raise StorageError(f"The transfer to or from the storage service did not finish in {self.seconds} s."
                               + (" Raise --timeout at both ends." if self.seconds < SECONDS else "")) from None
        except (http.client.HTTPException, OSError, UnicodeError):
            raise StorageError("Could not complete the request to the storage service.") from None
        finally:
            client.close()

    def upload(self, blob, sha256):
        if self.provider in ("aisense", "custom"):
            reply = self.request("POST", "max_downloads/3", 65536, blob)
            try:
                meta = json.loads(reply)
            except (ValueError, RecursionError):
                raise StorageError("The answer from the storage service is not valid.") from None
            if (not isinstance(meta, dict) or meta.get("sha256_hash") != sha256
                    or type(meta.get("bytes")) is not int or meta["bytes"] != len(blob)):
                raise StorageError("The storage service did not confirm the upload.")
            name = object_id(self.provider, meta.get("storage_id"))
            token = meta.get("delete_token")
            if isinstance(token, str) and HASH.fullmatch(token):
                self.tokens[name] = token
            return name
        name = secrets.token_hex(16)
        self.request("PUT", name, 65536, blob)
        return name

    def download(self, name, sha256, length):
        suffix = object_id(self.provider, name)
        if not isinstance(sha256, str) or not HASH.fullmatch(sha256):
            raise StorageError("The checksum of the encrypted file is not valid.")
        if self.provider in ("aisense", "custom"):
            suffix += "/sha256/" + sha256
        return self.request("GET", suffix, length)

    def delete(self, name):
        """Deletes what this process uploaded, before it expires. False for webdav, where the owner cleans up."""
        if self.provider == "webdav":
            return False
        token = self.tokens.pop(name, None)
        if token is None:
            raise StorageError("The storage service gave no token to delete it with.")
        reply = self.request("POST", name + "/delete", 65536, token=token)
        try:
            meta = json.loads(reply)
        except (ValueError, RecursionError):
            meta = None
        # ok is not asked for, but one that is there must not say the opposite.
        if not isinstance(meta, dict) or meta.get("id") != name or meta.get("deleted") is not True or meta.get("ok", True) is not True:
            raise StorageError("The storage service did not confirm the deletion.")
        return True

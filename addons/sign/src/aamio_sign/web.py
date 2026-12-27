"""One public HTTPS GET for a page the user names, its signature or a publisher's key list.

The address policy and the reasons are those of aamio-domain-keys. A site that
could not be read is unreachable. An answer that breaks a rule here is invalid.
On 404 and 410 the site has nothing at that address, and the caller says what
that means.
"""

from concurrent.futures import Future, TimeoutError as LookupTimeout
import http.client
import io
import ipaddress
import re
import socket
import ssl
import threading
import time

from .errors import Refused, invalid


_TIMEOUT = 5.0
_LOOKUPS = threading.BoundedSemaphore(4)
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_URL = re.compile(r"https://([A-Za-z0-9.-]+)(?::443)?((?:[/?][!-~]*)?)")
MAX_URL = 8187  # 8192 with .jws appended to the path

# Domain Keys address policy 1, shared through tests/domain_fetch_vectors.json.
# Exclude every IPv6 prefix outside global unicast, including mapped IPv4.
_GLOBAL_V6 = ipaddress.ip_network("2000::/3")
_DENIED = tuple(ipaddress.ip_network(net) for net in (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
    "172.16.0.0/12", "192.0.0.0/24", "192.0.2.0/24", "192.88.99.0/24", "192.168.0.0/16",
    "198.18.0.0/15", "198.51.100.0/24", "203.0.113.0/24", "224.0.0.0/4", "240.0.0.0/4",
    "2001::/23", "2001:db8::/32", "2002::/16", "3fff::/20",
))


class Absent(Exception):
    """The site answered 404 or 410. It has nothing at this address."""

    def __init__(self, http_status):
        super().__init__(http_status)
        self.http_status = http_status


def _unreachable(reason, error, **facts):
    return Refused("unreachable", reason, error, "Try again in a while. This says nothing about the signature.", **facts)


def _broken(reason, error, **facts):
    return invalid(reason, error, "The site has to be corrected before it can be read. "
                   "A copy you have can be checked with --public and a key list you trust.", **facts)


def _cut_short():
    return _unreachable("connection_closed", "The answer from the site stopped before it was complete")


def _not_http():
    return _broken("not_http", "The site did not answer with valid HTTP")


def validate_domain(domain: str) -> str:
    """Check a plain public DNS name using Domain Keys syntax. Return lowercase."""
    labels = domain.lower().split(".") if isinstance(domain, str) and domain.isascii() and len(domain) <= 253 else []
    if (len(labels) < 2 or any(not _LABEL.fullmatch(s) or s.startswith("xn--") for s in labels)
            or re.fullmatch(r"[0-9]+|0x[0-9a-f]+", labels[-1])
            or labels[-1] in ("local", "localhost", "internal", "onion")):
        raise invalid("invalid_domain", "This is not a public domain name", "Give the host alone, as in publisher.example.")
    return domain.lower()


def _target(url, limit=MAX_URL + 5):
    found = _URL.fullmatch(url) if isinstance(url, str) and len(url) <= limit else None
    if found is None or any(c in url for c in '#"<>\\^`{|}') or re.search(r"%(?![0-9a-fA-F]{2})", url):
        raise invalid("invalid_url", "This is not a public HTTPS address that can be signed or checked",
                      "Give the whole address in ASCII, as in https://publisher.example/page.html, "
                      f"with at most {MAX_URL} characters and without a user name or a #.")
    path = found[2]
    return validate_domain(found[1]), path if path.startswith("/") else "/" + path


def validate_url(url: str) -> None:
    """Check syntax offline. Public addresses are checked at connection time."""
    _target(url, MAX_URL)


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def _resolve(domain, deadline):
    # getaddrinfo has no timeout. Count pending lookups until they really exit.
    result = Future()

    def lookup():
        try:
            result.set_result(socket.getaddrinfo(domain, 443, 0, socket.SOCK_STREAM))
        except Exception as exc:
            result.set_exception(exc)
        finally:
            _LOOKUPS.release()

    if not _LOOKUPS.acquire(timeout=_remaining(deadline)):
        raise TimeoutError
    try:
        threading.Thread(target=lookup, daemon=True).start()
    except BaseException:
        _LOOKUPS.release()
        raise
    try:
        found = result.result(timeout=_remaining(deadline))
    except (TimeoutError, LookupTimeout):
        raise
    except (OSError, UnicodeError):
        raise _unreachable("dns", f"The name {domain} could not be looked up") from None
    addresses = []
    for family, _, _, _, sockaddr in found:
        ip = ipaddress.ip_address(sockaddr[0])
        if (family != (socket.AF_INET6 if ip.version == 6 else socket.AF_INET)
                or (ip.version == 6 and (ip.scope_id or ip not in _GLOBAL_V6))
                or any(ip in net for net in _DENIED)):
            raise invalid("target_not_public", f"The name {domain} leads to an address that is not public",
                          "Only sites on the public internet are read. Check the domain, or check a local copy with --public.")
        if (family, str(ip)) not in addresses:
            addresses.append((family, str(ip)))
    if not addresses:
        raise _unreachable("dns", f"The name {domain} has no address")
    return addresses


def _connect(domain, deadline):
    addresses = _resolve(domain, deadline)
    context = ssl.create_default_context()
    for i, (family, address) in enumerate(addresses):
        # Connect by checked numeric IP. Only TLS and Host use the original name.
        end = time.monotonic() + _remaining(deadline) / (len(addresses) - i)
        try:
            with socket.socket(family, socket.SOCK_STREAM) as raw:
                raw.settimeout(_remaining(end))
                raw.connect((address, 443))
                raw.settimeout(_remaining(end))
                return context.wrap_socket(raw, server_hostname=domain, suppress_ragged_eofs=False)
        except ssl.SSLError:
            raise
        except TimeoutError:
            if i == len(addresses) - 1:
                raise
        except OSError:
            if i == len(addresses) - 1:
                raise _unreachable("connect", f"No connection to {domain}") from None


class _HTTPFile(io.BufferedReader):
    # HTTPResponse otherwise tolerates EOF in headers and trailers. Every
    # body read must also be bounded, even with an invalid negative chunk size.
    def readline(self, size=-1):
        line = super().readline(size)
        if line.endswith(b"\r\n"):
            return line
        raise _not_http() if line.endswith(b"\n") or len(line) == size else _cut_short()

    def read(self, size=-1):
        if size < 0:
            raise _not_http()
        return super().read(size)


class _Reader(io.RawIOBase):
    """Keep one deadline across all HTTPResponse reads, even one byte at a time."""

    def __init__(self, connection, deadline):
        self.connection = connection
        self.deadline = deadline
        self.available = 16384  # headers
        self.limit = "header_limit"

    def makefile(self, mode):
        return _HTTPFile(self)

    def readable(self):
        return True

    def readinto(self, buffer):
        if not self.available:
            raise _broken(self.limit, "The answer from the site is too large")
        self.connection.settimeout(_remaining(self.deadline))
        count = self.connection.recv_into(buffer, min(self.available, len(buffer)))
        self.available -= count
        return count


def _read(connection, deadline, limit):
    reader = _Reader(connection, deadline)
    with http.client.HTTPResponse(reader, method="GET") as response:
        response.begin()
        status = response.status
        if status in (404, 410):
            raise Absent(status)
        if status in (300, 301, 302, 303, 307, 308):
            raise invalid("redirect_refused", f"The site answered with a redirect, HTTP {status}",
                          "Give the final address. A redirect is never followed.", http_status=status)
        if status != 200:
            raise _unreachable("http_status", f"The site answered HTTP {status}", http_status=status)
        headers = response.headers
        if headers.defects or any(len(headers.get_all(name, [])) > 1 for name in
                                 ("Content-Length", "Content-Encoding", "Transfer-Encoding")):
            raise _broken("bad_header", "The answer from the site has headers that contradict each other")
        if headers.get("Content-Encoding", "identity").lower() != "identity":
            raise _broken("content_encoding", "The site compressed the answer although it was asked for the exact bytes")
        if "Transfer-Encoding" in headers and (not response.chunked or "Content-Length" in headers):
            raise _broken("bad_header", "The answer from the site has headers that contradict each other")
        length = response.length
        if "Content-Length" in headers and (length is None or str(length) != headers["Content-Length"]):
            raise _broken("bad_header", "The answer from the site has an invalid Content-Length")
        too_large = _broken("body_limit", f"The answer from the site is larger than {limit} bytes")
        if length is not None and length > limit:
            raise too_large
        reader.available += limit + 65536  # allow HTTP chunk framing
        reader.limit = "body_limit"
        body = bytearray()
        while chunk := response.read(min(65536, limit + 1 - len(body))):
            body.extend(chunk)
            if len(body) > limit:
                raise too_large
        if length is not None and len(body) != length:
            raise _cut_short()
        _remaining(deadline)
        return bytes(body)


def fetch(url: str, limit: int, seconds: float | None = None) -> bytes:
    """Read exact bytes without redirects, proxies, cookies or decompression."""
    domain, target = _target(url)
    if type(limit) is not int or limit < 0:
        raise ValueError("Expected a non-negative byte limit")
    request = (f"GET {target} HTTP/1.1\r\nHost: {domain}\r\nAccept-Encoding: identity\r\n"
               "User-Agent: aamio-sign/1\r\nConnection: close\r\n\r\n").encode("ascii")
    deadline = time.monotonic() + (_TIMEOUT if seconds is None else seconds)
    try:
        with _connect(domain, deadline) as connection:
            connection.settimeout(_remaining(deadline))
            connection.sendall(request)
            return _read(connection, deadline, limit)
    except (TimeoutError, LookupTimeout):
        raise _unreachable("timeout", f"Reading {domain} timed out") from None
    except (ssl.SSLEOFError, ssl.SSLZeroReturnError, http.client.IncompleteRead):
        raise _cut_short() from None
    except ssl.SSLError:
        raise _unreachable("tls", f"The secure connection to {domain} could not be checked") from None
    except http.client.HTTPException:
        raise _not_http() from None
    except (OSError, RuntimeError):
        raise _unreachable("network", f"The connection to {domain} failed") from None

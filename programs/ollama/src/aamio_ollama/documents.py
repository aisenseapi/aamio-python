"""Read a single source chosen by the operator at sync time. Nothing here follows links or takes user input."""

import http.client
from html.parser import HTMLParser
import ipaddress
import os
from pathlib import Path
import re
import socket
import ssl
import stat
import threading
from urllib.parse import urlsplit

MAX_BYTES = 1 << 20
MAX_PARTS = 2048
PART_BYTES = 1400
TITLE_BYTES = 140
TIMEOUT = 5
TOTAL = 120
FORMATS = {".md", ".txt", ".htm", ".html"}
MEDIA = {"text/plain": ".txt", "text/markdown": ".md", "text/html": ".html"}


class DocumentError(ValueError):
    """A failed read must cancel this sync. No source data or path in the error."""


def _public(host):
    ip = ipaddress.ip_address(host)
    if not ip.is_global or ip.is_multicast or ip.is_reserved or "%" in host:
        return False
    if ip.version == 6 and (ip.ipv4_mapped or ip.sixtofour or ip.teredo or ip.is_site_local):
        return False
    return True


def validate(source):
    """Check the operator's absolute path or URL without touching the network or filesystem."""
    if not isinstance(source, str) or not source or re.search(r"[\x00-\x1f\x7f]", source):
        raise DocumentError("Expected a documentation file or HTTPS URL")
    local = Path(source)
    if local.is_absolute():
        if (local.suffix.lower() not in FORMATS or source.startswith(("//", "\\\\")) or local.drive.startswith("\\\\") or
                ":" in source[len(local.drive):] or ".." in local.parts):
            raise DocumentError("Expected a local .md, .txt, .html or .htm file")
        return
    if (not source.isascii() or len(source) > 4096 or re.search(r"[\s\\?#]", source)
            or not source.lower().startswith("https://")):
        raise DocumentError("Expected a local path or a direct HTTPS URL with no query or fragment")
    try:
        url = urlsplit(source)
        host = url.hostname
        if not host or url.username is not None or url.port not in (None, 443) or url.path.startswith("//"):
            raise ValueError
        literal = ":" in host or re.fullmatch(r"[\d.]+", host)
        authority = "[%s]" % host if ":" in host else host
        if url.netloc.lower() not in (authority, authority + ":443"):
            raise ValueError
        if literal:
            if not _public(host):
                raise ValueError
        elif (len(host) > 253 or "." not in host or
              any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in host.split("."))):
            raise ValueError
    except ValueError:
        raise DocumentError("Expected a public HTTPS host on port 443 without credentials") from None


def _end(sock):
    """Wake a read on this connection from another thread. The TLS state is left alone."""
    try:
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
    except OSError:
        pass


class _HTTPS(http.client.HTTPSConnection):
    """Connect directly to the checked numeric address. The TLS certificate and Host header use the original name."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.late = threading.Event()

    def stop(self):
        # TIMEOUT bounds one read. This ends a server that sends a little at a time.
        self.late.set()
        sock = self.sock
        if sock is not None:
            _end(sock)

    def connect(self):
        targets = socket.getaddrinfo(self.host, 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
        if not targets or not all(_public(address[0]) for *_, address in targets):
            raise DocumentError("Documentation host must resolve only to public addresses")
        family, kind, proto, _, address = targets[0]
        with socket.socket(family, kind, proto) as raw:
            raw.settimeout(TIMEOUT)
            raw.connect(address)
            # Handshake once the socket is known here, so stop can end that too.
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host, do_handshake_on_connect=False)
        if self.late.is_set():
            raise DocumentError("Documentation server took too long")
        self.sock.do_handshake()


def _https(url):
    # urlsplit removes brackets around an IPv6 host. With no explicit port, http.client
    # could treat the last element of that address as the destination port.
    conn = _HTTPS(url.hostname, port=443, timeout=TIMEOUT, context=ssl.create_default_context())
    limit = threading.Timer(TOTAL, conn.stop)
    limit.daemon = True
    limit.start()
    try:
        conn.request("GET", url.path or "/", headers={"Accept": ", ".join(MEDIA), "Accept-Encoding": "identity"})
        with conn.getresponse() as response:
            if response.status != 200:
                raise DocumentError("Documentation server did not return HTTP 200")
            media = response.getheader("Content-Type", "").partition(";")[0].strip().lower()
            if media not in MEDIA or response.getheader("Content-Encoding", "identity").lower() != "identity":
                raise DocumentError("Expected an uncompressed UTF-8 text, Markdown or HTML response")
            size = response.getheader("Content-Length")
            if size is None and not response.chunked:
                # A body that ends with the connection cannot be told from one cut short.
                raise DocumentError("Expected a response with a length or in chunks")
            if size is not None and (not size.isdecimal() or int(size) > MAX_BYTES or response.chunked):
                raise DocumentError("Unexpected documentation size")
            data = response.read(MAX_BYTES + 1)
            if size is not None and len(data) != int(size):
                raise DocumentError("Incomplete documentation response")
        if conn.late.is_set():
            raise DocumentError("Documentation server took too long")
        return data, MEDIA[media]
    except (DocumentError, OSError, ValueError, http.client.HTTPException):
        # Whatever the ended read raised, the limit is the reason.
        if conn.late.is_set():
            raise DocumentError("Documentation server took too long") from None
        raise
    finally:
        limit.cancel()
        conn.close()


def _file(path):
    for item in (*reversed(path.parents), path):
        info = item.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise DocumentError("Documentation paths must not include links")
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES:
        raise DocumentError("Expected a regular documentation file of at most 1 MiB")
    with path.open("rb") as handle:
        if not os.path.samestat(info, os.fstat(handle.fileno())):
            raise DocumentError("Documentation file changed during sync")
        data = handle.read(MAX_BYTES + 1)
    if len(data) != info.st_size:
        raise DocumentError("Documentation file changed during sync")
    return data, path.suffix.lower()


class _Page(HTMLParser):
    omit = {"nav", "menu", "header", "footer", "script", "style", "form", "noscript", "template",
            "iframe", "svg", "canvas", "object", "button", "select", "textarea", "dialog"}
    void = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    headings = {"title", "h1", "h2", "h3", "h4", "h5", "h6"}
    blocks = {"p", "section", "main", "article", "div", "li", "blockquote", "tr", "dt", "dd", "hr", "pre", "br"}

    def __init__(self):
        super().__init__()
        self.parts = []
        self.buffer = []
        self.skip = None
        self.depth = 0
        self.heading = self.pre = False

    def flush(self):
        text = "".join(self.buffer)
        self.buffer.clear()
        text = text.strip("\n") if self.pre else " ".join(text.split())
        if text.strip():
            self.parts.append((self.heading, text))

    def handle_starttag(self, tag, attrs):
        if self.skip:
            if tag == self.skip:
                self.depth += 1
            return
        a = {key: (value or "").lower() for key, value in attrs}
        style = "".join(a.get("style", "").split())
        if (tag in self.omit or "hidden" in a or a.get("aria-hidden") == "true"
                or a.get("role") in ("navigation", "banner", "contentinfo", "menu")
                or "hidden" in a.get("class", "").split()
                or "display:none" in style or "visibility:hidden" in style):
            if tag not in self.void:
                self.skip, self.depth = tag, 1
        elif tag in self.headings or tag in self.blocks:
            self.flush()
            self.heading = tag in self.headings
            self.pre = tag == "pre"
        elif tag in {"td", "th"}:
            self.buffer.append(" ")

    def handle_endtag(self, tag):
        if self.skip:
            if tag == self.skip:
                self.depth -= 1
                if not self.depth:
                    self.skip = None
        elif tag in self.headings or tag in self.blocks:
            self.flush()
            self.heading = self.pre = False

    def handle_data(self, data):
        if not self.skip:
            self.buffer.append(data)


def _blocks(text, fmt):
    if fmt in (".html", ".htm"):
        page = _Page()
        page.feed(text)
        page.close()
        page.flush()
        yield from page.parts
        return
    lines = []
    fence = None
    for line in text.split("\n"):
        if fence:
            lines.append(line)
            if line.strip().startswith(fence):
                fence = None
            continue
        heading = re.fullmatch(r"#{1,6}[ \t]+(.+)", line)
        if heading or not line.strip():
            if lines:
                yield False, "\n".join(lines)
                lines.clear()
            if heading:
                yield True, heading.group(1).strip()
        else:
            if line.lstrip().startswith(("```", "~~~")):
                fence = line.lstrip()[:3]
            lines.append(line)
    if lines:
        yield False, "\n".join(lines)


def _split(text):
    encoded = text.encode("utf-8")
    start = 0
    while len(encoded) - start > PART_BYTES:
        end = start + PART_BYTES
        for sep in (b"\n", b" "):
            boundary = encoded.rfind(sep, start + PART_BYTES // 2, end)
            if boundary >= 0:
                end = boundary + 1
                break
        while encoded[end] & 0xc0 == 0x80:
            end -= 1
        yield encoded[start:end].decode("utf-8")
        start = end
    yield encoded[start:].decode("utf-8")


def read(source):
    """Return ordered (title, passage) pairs. Never index an empty or partly downloaded document."""
    validate(source)
    try:
        raw, fmt = _file(Path(source)) if Path(source).is_absolute() else _https(urlsplit(source))
        if len(raw) > MAX_BYTES:
            raise DocumentError("Documentation source exceeds 1 MiB")
        text = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        if re.search(r"[\x00-\x08\x0b-\x1f\x7f]", text):
            raise DocumentError("Expected a UTF-8 text document")
        parts = []
        title = "Document"
        body = ""
        for heading, value in _blocks(text, fmt):
            if heading:
                if body:
                    parts.append((title, body))
                    body = ""
                title = value.encode("utf-8")[:TITLE_BYTES].decode("utf-8", "ignore").strip() or "Document"
            else:
                for chunk in _split(value):
                    if not chunk.strip():
                        continue
                    if body and len((body + "\n\n" + chunk).encode("utf-8")) > PART_BYTES:
                        parts.append((title, body))
                        body = ""
                    body = body + "\n\n" + chunk if body else chunk
            if len(parts) >= MAX_PARTS:
                raise DocumentError("Too many documentation sections")
        if body:
            parts.append((title, body))
        if not parts:
            raise DocumentError("Documentation source contains no readable text")
        return parts
    except DocumentError:
        raise
    except (OSError, ValueError, http.client.HTTPException, AssertionError) as error:
        raise DocumentError("Failed to read documentation (%s)" % type(error).__name__) from None

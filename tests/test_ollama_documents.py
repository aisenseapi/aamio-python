"""Only explicitly named documentation goes into the index. All network layers are local fakes."""

import io
import os
from pathlib import Path
import socket
import ssl
import sys
import threading
import time

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio_ollama import documents


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("No DNS queries or network connections are allowed")

    monkeypatch.setattr(socket, "getaddrinfo", unexpected)
    monkeypatch.setattr(socket, "socket", unexpected)


def test_markdown_preserves_headings_paragraphs_and_commands(tmp_path):
    path = tmp_path / "README.md"
    path.write_bytes(b"\xef\xbb\xbf# Getting started\r\n\r\nFirst step.\r\n\r\nSecond step.\r\n\r\n"
                     b"## Example\r\n```sh\r\n# comment\r\necho 'a  b' \\\r\n  --option\r\n```\r\n")
    assert documents.read(str(path)) == [
        ("Getting started", "First step.\n\nSecond step."),
        ("Example", "```sh\n# comment\necho 'a  b' \\\n  --option\n```"),
    ]


def test_html_visible_text_only(tmp_path):
    path = tmp_path / "index.HTML"
    path.write_text("""<!doctype html><html><head><title>Start</title><style>ignore</style></head>
        <body><header>banner</header><nav><a href="/">home</a></nav>
        <main><p>Read <strong>this</strong> &amp; <a href="/new">that</a>.</p>
        <span hidden><span>private</span>private</span><input hidden>
        <section aria-hidden="true">private</section><span style="display: none;">private</span>
        <div class="extra hidden">private</div><section role="navigation">nav</section>
        <menu>ignored</menu><form><p>do not submit</p></form><script>doNotRun()</script>
        <template>ignore</template><div style="VISIBILITY: hidden">ignore</div>
        <h2>First <em>command</em></h2><pre><code>echo 'two  words'
  echo '&lt;three&gt;'</code></pre><p>Done!</p></main><footer>footer</footer></body></html>""", encoding="utf-8")
    assert documents.read(str(path)) == [
        ("Start", "Read this & that."),
        ("First command", "echo 'two  words'\n  echo '<three>'\n\nDone!"),
    ]


@pytest.mark.parametrize("word", ["Æ", "🤖", "日", "a", "aè🤖日", "æ a 日! "])
def test_parts_are_bounded_by_utf8_bytes_and_stable(tmp_path, word):
    path = tmp_path / "notes.txt"
    body = (word * 1600).rstrip()
    path.write_text("# " + word * 150 + "\n" + body, encoding="utf-8")
    parts = documents.read(str(path))
    assert len(parts) > 1 and parts == documents.read(str(path))
    for title, text in parts:
        assert 0 < len(title.encode("utf-8")) <= 140
        assert 0 < len(text.encode("utf-8")) <= 1400
    assert "".join(text for _, text in parts) == body


def test_paragraph_boundary_preferred_and_path_not_in_title(tmp_path):
    path = tmp_path / "private-name.txt"
    path.write_text("A" * 1000 + "\n\n" + "B" * 700, encoding="utf-8")
    assert documents.read(str(path)) == [("Document", "A" * 1000), ("Document", "B" * 700)]


@pytest.mark.parametrize("suffix,data", [
    (".txt", b""), (".md", b"    "), (".htm", b"<script>private</script>"), (".md", b"# Empty"),
    (".html", b"\xff"), (".txt", b"private\x00file"), (".txt", b"\x07"), (".txt", b"\x7f"),
    (".toml", b"configuration"), (".ini", b"configuration"), (".json", b"{}"), (".db", b"SQLite"),
    (".txt", b"z" * (documents.MAX_BYTES + 1)), (".md", b"# title\ntext\n" * (documents.MAX_PARTS + 1)),
], ids=["empty", "space", "invisible", "empty-heading", "encoding", "nul", "control", "del", "toml",
        "ini", "json", "database", "bytes", "sections"])
def test_rejects_invalid_documents_without_naming_the_file(tmp_path, suffix, data):
    path = tmp_path / ("private-file" + suffix)
    path.write_bytes(data)
    with pytest.raises(documents.DocumentError) as exc:
        documents.read(str(path))
    assert "private" not in str(exc.value)


def test_no_missing_files_directories_or_symbolic_links(tmp_path, monkeypatch):
    path = tmp_path / "private.txt"
    with pytest.raises(documents.DocumentError, match="FileNotFoundError"):
        documents.read(str(path))
    path.mkdir()
    with pytest.raises(documents.DocumentError):
        documents.read(str(path))
    note = path / "note.txt"
    note.write_bytes(b"Private data")
    # Windows does not always permit creating symlinks. Return the link bit for a parent without needing that right.
    real = Path.lstat

    def as_link(item, *args, **kwargs):
        info = real(item, *args, **kwargs)
        return os.stat_result((0o120777, *info[1:])) if item == path else info

    monkeypatch.setattr(Path, "lstat", as_link)
    with pytest.raises(documents.DocumentError, match="links"):
        documents.read(str(note))


@pytest.mark.parametrize("source", [
    "guide.md", "../guide.md", "http://docs.example/secret", "file:///home/secret", "https://localhost/",
    "https://docs.example:8443/", "https://docs.example:/", "https://secret@docs.example/",
    "https://user:secret@docs.example/", "https://docs.example/path?secret", "https://docs.example/guide#secret",
    "https://docs.example/one two", "https://docs.example/\r\nsecret", "https://docs.example//secondary.example",
    "https://docs.example/\\secondary.example", "https://.docs.example/", "https://bad%.example/",
    "https://127.0.0.1/", "https://[::1]/", "https://[::ffff:127.0.0.1]/", "https://10.0.0.1/",
    "https://[fe80::2%25en0]/", "https://[fd00::1]/", "https://169.254.169.254/", "https://224.0.0.1/",
    "https://[2002:7f00:1::]/", "https://127.1/", "https://[", "", None,
])
def test_invalid_source_is_refused_before_read_or_lookup(source):
    with pytest.raises(documents.DocumentError) as exc:
        documents.read(source)
    assert "secret" not in str(exc.value)


class Wire:
    def __init__(self, reply):
        self.reply = reply
        self.messages = []
        self.connections = []
        self.lookups = []
        self.addresses = ["8.8.8.8"]
        self.names = []
        self.closed = self.shaken = False

    def dns(self, host, port, **kwargs):
        self.lookups.append((host, port))
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (ip, port)) for ip in self.addresses]

    def settimeout(self, seconds):
        assert 0 < seconds <= 5

    def connect(self, address):
        self.connections.append(address)

    def secure(self, context, raw, server_hostname, do_handshake_on_connect):
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        assert raw is self and do_handshake_on_connect is False
        self.names.append(server_hostname)
        return self

    def do_handshake(self):
        assert self.names and not self.shaken
        self.shaken = True

    def sendall(self, data):
        self.messages.append(data)

    def makefile(self, mode):
        return io.BytesIO(self.reply)

    def close(self):
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass


@pytest.fixture
def wire(monkeypatch):
    page = b"<h1>Docs</h1><p>Read <a href='https://other.example'>the guide</a>.</p>"
    mock = Wire(b"HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: %d\r\n\r\n" % len(page) + page)
    monkeypatch.setattr(socket, "getaddrinfo", mock.dns)
    monkeypatch.setattr(socket, "socket", lambda *args: mock)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", lambda ctx, raw, **kw: mock.secure(ctx, raw, **kw))
    monkeypatch.setenv("HTTPS_PROXY", "http://never.example/")
    return mock


def test_direct_https_checks_one_dns_answer_and_preserves_tls_name(wire):
    assert documents.read("HTTPS://DOCS.example:443/index") == [("Docs", "Read the guide.")]
    assert wire.lookups == [("docs.example", 443)]
    assert wire.connections == [("8.8.8.8", 443)] and wire.names == ["docs.example"] and wire.shaken
    assert wire.messages[0].startswith(b"GET /index HTTP/1.1\r\nHost: docs.example\r\n")
    assert len(wire.messages) == 1 and wire.closed


def test_ipv6_literal_keeps_the_complete_host(wire):
    host = "2606:4700:4700::1111"
    wire.addresses = [host]
    assert documents.read("https://[%s]/" % host)
    assert wire.lookups == [(host, 443)] and wire.names == [host]
    assert b"Host: [2606:4700:4700::1111]\r\n" in wire.messages[0]


@pytest.mark.parametrize("addresses", [[], ["127.0.0.1"], ["8.8.8.8", "172.16.15.14"], ["::1", "8.8.8.8"],
                                       ["0.0.0.0"], ["169.254.5.4"], ["ff02::1"]])
def test_entire_dns_answer_must_be_public(wire, addresses):
    wire.addresses = addresses
    with pytest.raises(documents.DocumentError):
        documents.read("https://docs.example/")
    assert not wire.connections


@pytest.mark.parametrize("reply", [
    b"HTTP/1.1 301 Moved\r\nLocation: https://other.example/private",
    b"HTTP/1.1 404 Missing", b"HTTP/1.1 200 OK", b"HTTP/1.1 200 OK\r\nContent-Type: application/json",
    b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Encoding: gzip",
    b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 3000",
    b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2097152",
    b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: unknown",
    b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: 7\r\nTransfer-Encoding: chunked",
    b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\r\n" + b"x" * (documents.MAX_BYTES + 1),
    b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\r\n<h1>Docs</h1><p>Half of the gui",
], ids=["redirect","not-found","type-missing","type-json","encoded","truncated","length","length-invalid",
        "ambiguous","unbounded","undelimited"])
def test_bad_response_does_not_become_a_document_or_follow_redirect(wire, reply):
    wire.reply = reply + b"\r\n\r\nprivate"
    with pytest.raises(documents.DocumentError) as exc:
        documents.read("https://docs.example/private")
    assert len(wire.messages) == 1 and wire.closed
    assert "private" not in str(exc.value)


def chunks(*pieces):
    return b"".join(b"%x\r\n%s\r\n" % (len(piece), piece) for piece in pieces)


def test_chunked_response_is_read_whole_and_never_in_part(wire):
    head = b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nTransfer-Encoding: chunked\r\n\r\n"
    wire.reply = head + chunks(b"First part. ", b"Second part.") + b"0\r\n\r\n"
    assert documents.read("https://docs.example/guide") == [("Document", "First part. Second part.")]
    # The connection ended before the last chunk. With no length either, only the chunks say it is not all.
    for reply in (head + chunks(b"First part. ", b"Second part."), head + chunks(b"First part. ") + b"c\r\nSecond",
                  head + chunks(b"z" * (documents.MAX_BYTES + 1)) + b"0\r\n\r\n"):
        wire.reply = reply
        with pytest.raises(documents.DocumentError):
            documents.read("https://docs.example/guide")
    assert wire.closed


class Slow(io.RawIOBase):
    """What the server sent so far, and then a read that waits until the connection is ended from outside."""

    def __init__(self, sent, ended):
        self.sent, self.ended = io.BytesIO(sent), ended

    def readable(self):
        return True

    def readinto(self, buffer):
        data = self.sent.read(len(buffer))
        if not data:
            assert self.ended.wait(10), "The read was never ended"
            return 0
        buffer[:len(data)] = data
        return len(data)


@pytest.mark.parametrize("sent", [b"", b"HTTP/1.1 200 OK\r\nContent-Ty",
                                  b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 20\r\n\r\nslow",
                                  b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nTransfer-Encoding: chunked\r\n\r\n4\r\nslow\r\n"],
                         ids=["handshake", "headers", "length", "chunks"])
def test_whole_read_is_limited_and_a_server_that_goes_on_is_ended(wire, monkeypatch, sent):
    ended = threading.Event()
    seen = []
    monkeypatch.setattr(documents, "TOTAL", 0.2)
    monkeypatch.setattr(documents, "_end", lambda sock: (seen.append(sock), ended.set()))
    if sent:
        wire.makefile = lambda mode: io.BufferedReader(Slow(sent, ended))
    else:
        def shake():
            assert ended.wait(10), "The handshake was never ended"
            raise ssl.SSLError("the socket was shut")

        wire.do_handshake = shake
    began = time.monotonic()
    with pytest.raises(documents.DocumentError) as exc:
        documents.read("https://docs.example/guide")
    assert seen == [wire] and time.monotonic() - began < 5 and wire.closed
    assert "took too long" in str(exc.value)


def test_limit_that_passes_before_the_socket_is_known_ends_the_read_before_the_handshake(wire, monkeypatch):
    seen = []
    monkeypatch.setattr(documents, "TOTAL", 0.05)
    monkeypatch.setattr(documents, "_end", seen.append)
    wire.connect = lambda address: time.sleep(0.5)
    with pytest.raises(documents.DocumentError, match="took too long"):
        documents.read("https://docs.example/guide")
    assert not seen and not wire.shaken and not wire.messages and wire.closed


def test_limit_is_cancelled_when_the_read_is_over(wire, monkeypatch):
    made = []

    class Limit(threading.Timer):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            made.append(self)

    monkeypatch.setattr(threading, "Timer", Limit)
    assert documents.read("https://docs.example/guide") == [("Docs", "Read the guide.")]
    wire.reply = b"HTTP/1.1 404 Missing\r\n\r\n"
    with pytest.raises(documents.DocumentError):
        documents.read("https://docs.example/guide")
    assert len(made) == 2
    for limit in made:
        # Left running, it would wait out the whole limit with the connection in hand.
        limit.join(5)
        assert limit.daemon and limit.finished.is_set() and not limit.is_alive()

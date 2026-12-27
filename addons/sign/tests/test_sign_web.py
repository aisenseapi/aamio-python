"""Offline tests of the HTTPS reader, including real HTTP response parsing."""

import io
import json
from pathlib import Path
import socket
import ssl
import threading
import unittest
from unittest.mock import MagicMock, patch

from aamio_sign import web


URL = "https://example.org"
PUBLIC = "93.184.216.34"


def answer(address):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    return family, socket.SOCK_STREAM, 0, "", (address, 443)


class TestSignWeb(unittest.TestCase):
    def setUp(self):
        self.dns = self.mock(web.socket, "getaddrinfo")
        self.dns.return_value = [answer(PUBLIC)]
        self.raw = self.mock(web.socket, "socket").return_value.__enter__.return_value
        self.wrap = self.mock(web.ssl, "create_default_context").return_value.wrap_socket
        self.conn = self.wrap.return_value.__enter__.return_value

    def mock(self, module, name):
        change = patch.object(module, name)
        self.addCleanup(change.stop)
        return change.start()

    def serve(self, data):
        reply = io.BytesIO(data)
        self.conn.recv_into.side_effect = lambda buf, size: reply.readinto(memoryview(buf)[:size])

    def test_domains_and_urls_are_checked_before_dns(self):
        self.assertEqual(web.validate_domain("A.Example.Org"), "a.example.org")
        for name in (None, "", "localhost", "host.local", ".example.org", "example.org.",
                     "user@example.org", "example.org:443", "example.org/path", "127.0.0.1",
                     "127.1", "0x7f000001", "foo.0x0a", "[::1]", "a..b", "x.å", "a" * 64 + ".org"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                web.validate_domain(name)
        for url in (None, "", "http://example.org", "//example.org", "https://a@b.org",
                    "https://@b.org", "https://127.0.0.1", "https://[::1]", " " + URL,
                    URL + "#", URL + "/#fragment", URL + ":80", URL + ":", URL + "/å", URL + '/"x"',
                    URL + "/a b", URL + "/bad%escape", URL + "\\path", URL + "/a\r\nX:evil"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                web.fetch(url, 1024)
        for limit in (None, -1, 2.5, True):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                web.fetch(URL, limit)
        self.assertIsNone(web.validate_url(URL + ":443/a%20b?x=1&y=2"))
        with self.assertRaises(ValueError):
            web.validate_url(URL + "/" + "a" * (8190 - len(URL)))
        self.dns.assert_not_called()

    def test_exact_bytes_and_target_with_one_pinned_lookup(self):
        self.serve(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\n\x00\xff\r\n")
        data = web.fetch("https://EXAMPLE.org:443/pub%20key?x=1&y=2", 4)
        self.assertEqual(data, b"\x00\xff\r\n")
        self.dns.assert_called_once_with("example.org", 443, 0, socket.SOCK_STREAM)
        self.raw.connect.assert_called_once_with((PUBLIC, 443))
        self.wrap.assert_called_once_with(self.raw, server_hostname="example.org", suppress_ragged_eofs=False)
        self.conn.sendall.assert_called_once_with(
            b"GET /pub%20key?x=1&y=2 HTTP/1.1\r\nHost: example.org\r\nAccept-Encoding: identity\r\n"
            b"User-Agent: aamio-sign/1\r\nConnection: close\r\n\r\n")

    def test_framing_and_content_limits(self):
        for reply in (b"\r\nabc", b"Content-Length: 3\r\n\r\nabc",
                      b"Transfer-Encoding: chunked\r\n\r\n1\r\na\r\n2\r\nbc\r\n0\r\n\r\n"):
            wire = b"HTTP/1.1 200 OK\r\n" + reply
            with self.subTest(reply=reply):
                self.serve(wire)
                self.assertEqual(web.fetch(URL, 3), b"abc")
                self.serve(wire)
                with self.assertRaises(ValueError):
                    web.fetch(URL, 2)
        self.serve(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
        self.assertEqual(web.fetch(URL + "?", 0), b"")
        self.assertTrue(self.conn.sendall.call_args.args[0].startswith(b"GET /? HTTP/1.1"))

    def test_reject_bad_framing_compression_and_oversized_headers(self):
        for head in (b"Content-Encoding: gzip", b"Transfer-Encoding: gzip", b"Content-Length: -1",
                     b"Content-Length: 4", b"Content-Length: 1\r\nContent-Length: 1",
                     b"Transfer-Encoding: chunked\r\nContent-Length: 1", b"Transfer-Encoding: chunked",
                     b"X-Long: " + b"a" * 16384):
            with self.subTest(head=head[:50]), self.assertRaises(ValueError):
                self.serve(b"HTTP/1.1 200 OK\r\n" + head + b"\r\n\r\na")
                web.fetch(URL, 32)

    def test_redirect_is_never_followed(self):
        self.serve(b"HTTP/1.1 302 Found\r\nLocation: https://elsewhere.org\r\n\r\n")
        with self.assertRaisesRegex(ValueError, "302"):
            web.fetch(URL, 100)
        self.dns.assert_called_once()
        self.conn.sendall.assert_called_once()

    def test_reject_truncated_framing_and_negative_chunk_size(self):
        for wire in (b"Content-Length: 0\r\n", b"Transfer-Encoding: chunked\r\n\r\n0\r\n",
                     b"Transfer-Encoding: chunked\r\n\r\n-12345678901234567890\r\n\r\n"):
            with self.subTest(wire=wire), self.assertRaises(ValueError):
                self.serve(b"HTTP/1.1 200 OK\r\n" + wire)
                web.fetch(URL, 10)

    def test_private_address_poisons_the_whole_answer(self):
        for address in ("127.0.0.1", "::1", "192.168.0.1", "169.254.169.254", "::ffff:1.1.1.1"):
            self.dns.return_value = [answer(PUBLIC), answer(address)]
            with self.subTest(address=address), self.assertRaises(ValueError):
                web.fetch(URL, 32)
        self.raw.connect.assert_not_called()

    def test_shared_address_policy_when_in_checkout(self):
        path = Path(__file__).resolve().parents[3] / "tests/domain_fetch_vectors.json"
        if not path.is_file():
            self.skipTest("Address vectors are part of the core test suite")
        vectors = json.loads(path.read_text(encoding="utf8"))
        for address in vectors["refused"]:
            with self.subTest(address=address), self.assertRaises(ValueError):
                self.dns.return_value = [answer(address)]
                web.fetch(URL, 1)
        self.raw.connect.assert_not_called()
        for address in vectors["public"]:
            with self.subTest(address=address):
                self.dns.return_value = [answer(address)]
                self.serve(b"HTTP/1.0 200 OK\r\n\r\na")
                self.assertEqual(web.fetch(URL, 1), b"a")

    def test_bad_certificate_stops_before_sending(self):
        self.dns.return_value = [answer(PUBLIC), answer("8.8.8.8")]
        self.wrap.side_effect = ssl.SSLCertVerificationError()
        with self.assertRaises(ValueError):
            web.fetch(URL, 10)
        self.raw.connect.assert_called_once()
        self.conn.sendall.assert_not_called()

    def test_dns_timeout_prevents_late_connection(self):
        done = threading.Event()
        self.dns.side_effect = lambda *args: done.wait(2) and [answer(PUBLIC)]
        try:
            with patch.object(web, "_TIMEOUT", 0.05), self.assertRaisesRegex(ValueError, "timed out"):
                web.fetch(URL, 10)
        finally:
            done.set()
        self.raw.connect.assert_not_called()

    def test_one_deadline_even_for_a_slow_trickle(self):
        clock = MagicMock()
        clock.monotonic.return_value = 0.0

        def trickle(buffer, size):
            clock.monotonic.return_value += 1
            buffer[0] = ord("a")
            return 1

        self.conn.recv_into.side_effect = trickle
        with patch.object(web, "time", clock), self.assertRaisesRegex(ValueError, "timed out"):
            web.fetch(URL, 32)
        self.assertEqual(self.conn.recv_into.call_count, web._TIMEOUT)

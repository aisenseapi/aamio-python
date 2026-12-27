"""What a person and a program are told: who can read the files, what differs, and what a site that cannot be read means."""

import errno
import io
import json
import os
from pathlib import Path
import socket
import ssl
import stat
import tempfile
import unicodedata
import unittest
from unittest.mock import patch

from aamio_sign import operations, process, signatures, verifyum, web
from aamio_sign.errors import EXIT, Refused


DOMAIN = "publisher.example"
KEYS_AT = "https://publisher.example/.well-known/aamio-signing-keys.json"


class AnswerTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.public = self.root / "keys.json"
        self.file = self.root / "addon.zip"
        self.file.write_bytes(b"abc")
        for module, name in ((web, "fetch"), (verifyum, "_request")):
            change = patch.object(module, name, side_effect=AssertionError("unexpected network access"))
            setattr(self, name, change.start())
            self.addCleanup(change.stop)

    def ask(self, action, code=0, /, kind="command", **args):
        reply = process.handle({"aamio_addon": 2, "kind": kind, "name": action, "state_dir": str(self.home), "arguments": args})
        self.assertEqual(reply["exit_code"], code, reply)
        result = reply["result"]
        if code:
            self.assertTrue(result["reason"] and result["fix"], result)
        return result

    def signed(self, **args):
        self.kid = self.ask("keygen", out=str(self.public))["kid"]
        return self.ask("create", file=str(self.file), **args)

    def check(self, code=0, target=None, **args):
        return self.ask("verify", code, target=str(target or self.file), public=str(self.public), **args)

    # Who can read the files.

    @unittest.skipUnless(os.name == "posix", "Windows has no permission bits to look at")
    def test_a_web_server_can_read_what_is_published_and_only_the_owner_the_key(self):
        before = os.umask(0o022)
        self.addCleanup(os.umask, before)
        report, receipt = self.root / "report.html", self.root / "receipt.json"
        made = self.signed()
        self.check(report=str(report))
        self._request.side_effect = verifyum._Unavailable()
        self.assertEqual(self.ask("create", 5, file=str(self.file), verifyum=str(receipt))["status"], "proof_unavailable")
        modes = {path.name: stat.S_IMODE(path.stat().st_mode) for path in
                 (self.public, Path(made["signature"]), report, receipt, self.home / "publisher.ed25519")}
        self.assertEqual(modes, {"keys.json": 0o644, "addon.zip.jws": 0o644, "report.html": 0o644,
                                 "receipt.json": 0o600, "publisher.ed25519": 0o600})
        os.umask(0o077)
        again = self.root / "again.json"
        self.ask("public", out=str(again))
        self.assertEqual(stat.S_IMODE(again.stat().st_mode), 0o600, "a person who closes new files to others gets that")

    @unittest.skipUnless(os.name == "posix", "Windows has no permission bits to look at")
    def test_a_key_others_can_read_is_not_used(self):
        self.signed()
        os.chmod(self.home / "publisher.ed25519", 0o644)
        self.assertEqual(self.ask("create", 2, file=str(self.file))["reason"], "publisher_key_open")

    # The name and the content are told apart.

    def test_a_renamed_copy_is_told_from_changed_content(self):
        made = self.signed()
        renamed = self.root / "addon (1).zip"
        renamed.write_bytes(self.file.read_bytes())
        said = self.check(3, renamed, signature=made["signature"])
        self.assertEqual((said["status"], said["reason"], said["content_matches"], said["signature_verified"]), ("mismatch", "name_differs", True, False))
        self.assertEqual(said["signed"], made["record"])
        self.assertIn("addon.zip", said["error"])
        self.assertIn("Rename your copy to addon.zip", said["fix"])
        renamed.write_bytes(b"abd")
        said = self.check(3, renamed, signature=made["signature"])
        self.assertEqual((said["reason"], said["content_matches"]), ("other_content", False))
        self.file.write_bytes(b"abd")
        said = self.check(3)
        self.assertEqual((said["reason"], said["content_matches"]), ("content_differs", False))
        self.assertNotIn("ename", said["fix"])

    def test_a_page_and_a_file_are_told_apart(self):
        url = "https://publisher.example/addon.html"
        self.signed(url=url)
        said = self.check(3)
        self.assertEqual((said["reason"], said["content_matches"]), ("kind_differs", True))
        self.assertIn("--url " + url, said["fix"])
        self.assertEqual(self.check(url=url)["status"], "verified")
        self.assertEqual(self.check(3, url=url + "?a")["reason"], "url_differs")

    def test_the_name_on_disk_is_signed_whatever_letters_were_typed(self):
        self.ask("keygen", out=str(self.public))
        typed = self.root / "ADDON.ZIP"
        if not typed.exists():
            self.skipTest("this disk tells upper and lower case apart, so the two are different files")
        made = self.ask("create", file=str(typed))
        self.assertEqual(made["record"]["name"], "addon.zip")
        self.assertEqual(Path(made["signature"]).name, "addon.zip.jws")
        self.assertIn("addon.zip.jws", os.listdir(self.root))
        self.assertEqual(self.check(target=typed)["status"], "verified")

    def test_the_name_is_found_in_the_folder_where_the_system_cannot_say_it(self):
        # macOS opens a file whatever the case and whichever way an accent is written, and does not say the name on disk.
        typed = self.root / "ADDON.ZIP"
        with patch.object(operations.os, "name", "posix"), patch.object(operations.os.path, "samefile", return_value=True):
            self.assertEqual(operations._name(typed), "addon.zip")
            self.assertEqual(operations._name(self.file), "addon.zip")
            self.assertEqual(operations._name(self.root / "other.zip"), "other.zip")
        with patch.object(operations.os, "name", "posix"), patch.object(operations.os.path, "samefile", return_value=False):
            self.assertEqual(operations._name(typed), "ADDON.ZIP", "another file is never taken for this one")

    def test_a_name_with_an_accent_is_the_same_from_a_mac_and_from_windows(self):
        composed = "H\u00e5kon.txt"
        apart = unicodedata.normalize("NFD", composed)
        self.assertNotEqual(composed, apart)
        folders = [self.root / "mac", self.root / "windows"]
        for folder, name in zip(folders, (apart, composed)):
            folder.mkdir()
            (folder / name).write_bytes(b"abc")
        self.ask("keygen", out=str(self.public))
        made = self.ask("create", file=str(folders[0] / apart))
        self.assertEqual(made["record"]["name"], composed)
        for folder, name in zip(folders, (apart, composed)):
            self.assertEqual(self.check(target=folder / name, signature=made["signature"])["status"], "verified")
        self.fetch.side_effect = lambda url, limit: self.public.read_bytes()
        self.ask("aamio_addon_sign_verify", kind="tool", domain=DOMAIN, name=apart, text="abc", signature=Path(made["signature"]).read_text())

    # A file without a signature, and a signature that is in the way.

    def test_a_missing_signature_is_nothing_to_check_and_no_site_is_asked(self):
        self.ask("keygen", out=str(self.public))
        said = self.check(4)
        self.assertEqual((said["status"], said["reason"], said["signature_verified"]), ("no_signature", "no_signature", False))
        self.assertIn("addon.zip.jws", said["error"])
        self.assertEqual(self.ask("verify", 4, target=str(self.file), domain=DOMAIN)["status"], "no_signature")
        self.assertEqual(self.ask("verify", 2, target=str(self.root / "gone.zip"), domain=DOMAIN)["reason"], "file_not_found")
        self.assertEqual(self.ask("verify", 2, target=str(self.root), domain=DOMAIN)["reason"], "not_a_file")
        self.fetch.assert_not_called()

    def test_an_old_signature_is_never_replaced(self):
        made = self.signed()
        before = Path(made["signature"]).read_bytes()
        self.assertEqual(self.ask("create", file=str(self.file)), made, "the same content gives the same signature again")
        self.file.write_bytes(b"next")
        said = self.ask("create", 2, file=str(self.file))
        self.assertEqual((said["reason"], said["signed"]), ("signature_exists", False))
        self.assertNotIn("Errno", said["error"])
        self.assertEqual(Path(made["signature"]).read_bytes(), before)

    def test_what_is_in_the_way_is_said_before_anything_is_done(self):
        taken = self.root / "taken.html"
        taken.write_text("mine")
        self.assertEqual(self.ask("keygen", 2, out=str(taken))["reason"], "output_exists")
        self.assertEqual(self.ask("keygen", 2, out=str(self.root / "no folder" / "keys.json"))["reason"], "file_not_written")
        self.assertEqual(os.listdir(self.home), [], "no key was made")
        self.assertEqual(self.ask("create", 2, file=str(self.file))["reason"], "no_publisher_key")
        self.signed()
        self.assertEqual(self.ask("verify", 2, target="https://publisher.example/", domain=DOMAIN, report=str(taken))["reason"], "output_exists")
        self.fetch.assert_not_called()
        self.assertEqual(taken.read_text(), "mine")
        self.assertEqual(self.ask("keygen", 2, out=str(self.root / "more.json"))["reason"], "publisher_key_exists")

    # A disk that is full. Every write fails once, after its file is made, and the same command works when there is room.

    def full(self, at=1):
        turn, sync = [], os.fsync

        def fsync(fd):
            turn.append(fd)
            if len(turn) == at:
                raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
            return sync(fd)

        return patch.object(os, "fsync", side_effect=fsync)

    def test_half_a_key_is_not_left_to_be_taken_for_one(self):
        with self.full():
            said = self.ask("keygen", 2, out=str(self.public))
        self.assertEqual((said["reason"], os.listdir(self.home), self.public.exists()), ("file_not_written", [], False))
        self.assertIn("room", said["fix"])
        with self.full(2):
            said = self.ask("keygen", 2, out=str(self.public))
        self.assertIn("kept in this home", said["error"])
        self.assertIn("addon sign public", said["fix"])
        self.assertFalse(self.public.exists())
        key = (self.home / "publisher.ed25519").read_bytes()
        self.assertEqual(len(key), 32)
        self.assertEqual(self.ask("public", out=str(self.public))["status"], "exported")
        self.assertEqual((self.home / "publisher.ed25519").read_bytes(), key)
        # A power cut can still leave an empty file, and somebody who never had a key has no backup to restore.
        (self.home / "publisher.ed25519").write_bytes(b"")
        said = self.ask("create", 2, file=str(self.file))
        self.assertEqual(said["reason"], "publisher_key_damaged")
        self.assertIn("keygen", said["fix"])

    def test_a_signature_and_a_report_that_were_not_written_can_be_written_again(self):
        self.ask("keygen", out=str(self.public))
        sidecar, report = self.root / "addon.zip.jws", self.root / "report.html"
        with self.full():
            said = self.ask("create", 2, file=str(self.file))
        self.assertEqual((said["reason"], said["signed"], sidecar.exists()), ("file_not_written", False, False))
        self.assertTrue(self.ask("create", file=str(self.file))["signed"])
        with self.full():
            said = self.check(2, report=str(report))
        self.assertEqual((said["status"], said["reason"], report.exists()), ("invalid", "file_not_written", False))
        self.assertTrue(said["signature_verified"], "the report failed and the signature did not")
        self.assertNotIn("report", said)
        self.assertEqual(self.check(report=str(report))["report"], str(report))

    def test_half_a_receipt_does_not_stop_the_next_try(self):
        self.signed()
        receipt = self.root / "receipt.json"
        with self.full():
            said = self.ask("create", 2, file=str(self.file), verifyum=str(receipt))
        self.assertEqual((said["reason"], said["signed"], receipt.exists()), ("proof_receipt_not_written", True, False))
        self.assertIn("run the same command again", said["fix"])
        self._request.assert_not_called()
        said = self.ask("create", 2, file=str(self.file), verifyum=str(self.root / "no folder" / "receipt.json"))
        self.assertEqual(said["reason"], "proof_receipt_not_written")
        self._request.assert_not_called()
        self._request.side_effect = verifyum._Unavailable()
        self.assertEqual(self.ask("create", 5, file=str(self.file), verifyum=str(receipt))["status"], "proof_unavailable")
        draft = receipt.read_bytes()
        # Verifyum has answered, and its answer finds no room: the draft is as it was, and the next try takes it up.
        self._request.side_effect = None
        self._request.return_value = {"proof_id": "01" + "a" * 24, "network": "mainnet-beta", "status": "queued"}
        with self.full():
            said = self.ask("create", 2, file=str(self.file), verifyum=str(receipt))
        self.assertEqual((said["reason"], receipt.read_bytes()), ("proof_receipt_not_written", draft))
        self.assertEqual(self.ask("create", 4, file=str(self.file), verifyum=str(receipt))["status"], "proof_pending")
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["addon.zip", "addon.zip.jws", "home", "keys.json", "receipt.json"])

    def test_a_line_break_an_editor_added_does_not_hurt_and_a_changed_signature_does(self):
        made = self.signed()
        token = Path(made["signature"])
        before = token.read_bytes()
        token.write_bytes(before + b"\r\n")
        report = self.root / "report.html"
        self.assertEqual(self.check(report=str(report))["status"], "verified")
        self.assertIn('"' + before.decode() + '"', report.read_text(encoding="utf-8"))
        for changed in (b"\xef\xbb\xbf" + before, before.replace(b".", b" ", 1), before.decode().encode("utf-16"), b""):
            token.write_bytes(changed)
            self.assertEqual(self.check(2)["reason"], "invalid_signature_file")

    def test_a_signature_written_as_json_is_said_to_be_another_kind(self):
        """As a tool that takes more than one signature writes it. The publisher would only send the same file again."""
        made = self.signed()
        token = Path(made["signature"])
        header, payload, signature = token.read_text(encoding="ascii").split(".")
        for text in (json.dumps({"payload": payload, "protected": header, "signature": signature}),
                     "\n" + json.dumps({"payload": payload, "signatures": [{"protected": header, "signature": signature}] * 2}, indent=1) + "\n"):
            token.write_text(text, encoding="ascii", newline="\n")
            said = self.check(2)
            self.assertEqual((said["status"], said["reason"]), ("invalid", "invalid_signature_file"))
            self.assertIn("written as JSON", said["error"])
            self.assertNotIn("again", said["fix"])

    # A site that cannot be read says nothing about the signature.

    def test_the_exit_code_tells_no_answer_from_a_wrong_answer(self):
        self.assertEqual(EXIT, {"invalid": 2, "mismatch": 3, "no_signature": 4, "no_key_list": 4, "no_page": 4, "unreachable": 5})
        self.signed()
        page = "https://publisher.example/news.html"
        sidecar = page + ".jws"
        self.ask("create", file=str(self.file), url=page, signature=str(self.root / "page.jws"))
        site = {KEYS_AT: self.public.read_bytes(), sidecar: (self.root / "page.jws").read_bytes(), page: b"abc"}
        lost = Refused("unreachable", "timeout", "timed out", "Try again.")

        def fetch(url, limit, seconds=5):
            asked.append((url, limit, seconds))
            if isinstance(site[url], Exception):
                raise site[url]
            return site[url]

        self.fetch.side_effect = fetch
        asked = []
        self.assertEqual(self.ask("verify", target=page, domain=DOMAIN)["status"], "verified")
        self.assertEqual(asked, [(KEYS_AT, 65536, 5), (sidecar, 16386, 5), (page, 16 * 1024 * 1024, 60)])
        for url, gone in ((KEYS_AT, "no_key_list"), (sidecar, "no_signature"), (page, "no_page")):
            kept = site[url]
            site[url] = web.Absent(404)
            said = self.ask("verify", 4, target=page, domain=DOMAIN)
            self.assertEqual((said["status"], said["http_status"], said["signature_verified"]), (gone, 404, False))
            site[url] = lost
            said = self.ask("verify", 5, target=page, domain=DOMAIN)
            self.assertEqual((said["status"], said["reason"], said["signature_verified"]), ("unreachable", "timeout", False))
            site[url] = kept
        site[page] = b"abd"
        self.assertEqual(self.ask("verify", 3, target=page, domain=DOMAIN)["reason"], "content_differs")
        site[KEYS_AT] = web.Absent(410)
        said = self.ask("aamio_addon_sign_verify", 4, kind="tool", domain=DOMAIN, name="addon.zip", text="abc", signature="x")
        self.assertEqual((said["status"], said["http_status"]), ("no_key_list", 410))
        self.assertIn(operations.KEY_PATH, said["error"])

    def test_the_report_does_not_need_the_publishers_own_kid(self):
        self.signed()
        key = json.loads(self.public.read_bytes())["keys"][0]
        del key["kid"]
        self.public.write_text(json.dumps({"keys": [{"kty": "RSA", "n": "AQAB", "e": "AQAB"}, key]}))
        report = self.root / "report.html"
        self.assertEqual(self.check(report=str(report))["kid"], self.kid)
        page = report.read_text(encoding="utf-8")
        self.assertIn('x = "' + key["x"] + '"', page)
        self.assertIn('expectedKid = "' + self.kid + '"', page)

    def test_a_fault_in_the_work_is_not_blamed_on_the_arguments(self):
        self.assertEqual(self.ask("verify", 2)["reason"], "invalid_arguments")
        self.assertEqual(self.ask("create", 2, file="x", colour="blue")["reason"], "invalid_arguments")
        self.assertEqual(self.ask("rotate", 2)["reason"], "unknown_request")
        self.signed()
        with patch.object(signatures, "verify", side_effect=TypeError("a fault here")), self.assertRaisesRegex(TypeError, "a fault here"):
            self.check()


class SiteTests(unittest.TestCase):
    """The reasons of aamio-domain-keys, from the real reader over a connection that is made up."""

    def setUp(self):
        self.dns = self.mock(web.socket, "getaddrinfo")
        self.dns.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", 443))]
        self.raw = self.mock(web.socket, "socket").return_value.__enter__.return_value
        self.wrap = self.mock(web.ssl, "create_default_context").return_value.wrap_socket
        self.connection = self.wrap.return_value.__enter__.return_value

    def mock(self, module, name):
        change = patch.object(module, name)
        self.addCleanup(change.stop)
        return change.start()

    def said(self, reply=None):
        if reply is not None:
            wire = io.BytesIO(reply)
            self.connection.recv_into.side_effect = lambda buffer, size: wire.readinto(memoryview(buffer)[:size])
        with self.assertRaises(Refused) as stopped:
            web.fetch("https://publisher.example/a", 8)
        self.assertTrue(str(stopped.exception) and stopped.exception.fix)
        return stopped.exception.status, stopped.exception.reason

    def test_an_answer_that_breaks_a_rule_is_invalid(self):
        for reply, reason in (
            (b"HTTP/1.1 301 Moved\r\nLocation: https://publisher.example/b\r\n\r\n", "redirect_refused"),
            (b"HTTP/1.1 307 Moved\r\nLocation: /b\r\n\r\n", "redirect_refused"),
            (b"HTTP/1.1 200 OK\r\nContent-Encoding: gzip\r\n\r\nabc", "content_encoding"),
            (b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\nabcdefghi", "body_limit"),
            (b"HTTP/1.1 200 OK\r\n\r\nabcdefghi", "body_limit"),
            (b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\nab", "bad_header"),
            (b"HTTP/1.1 200 OK\r\nContent-Length: 1\r\nTransfer-Encoding: chunked\r\n\r\nab", "bad_header"),
            (b"HTTP/1.1 200 OK\r\nX: " + b"a" * 17000 + b"\r\n\r\n", "header_limit"),
            (b"HTTP/1.1 200 OK\nContent-Length: 1\n\na", "not_http"),
            (b"SSH-2.0-OpenSSH_9.6\r\n", "not_http"),
        ):
            with self.subTest(reason=reason, reply=reply[:60]):
                self.assertEqual(self.said(reply), ("invalid", reason))

    def test_no_answer_is_unreachable(self):
        for reply, reason in (
            (b"HTTP/1.1 500 Oops\r\n\r\n", "http_status"),
            (b"HTTP/1.1 403 Forbidden\r\n\r\n", "http_status"),
            (b"HTTP/1.1 429 Slow down\r\n\r\n", "http_status"),
            (b"", "connection_closed"),
            (b"HTTP/1.1 200 OK\r\nContent-Le", "connection_closed"),
            (b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nabc", "connection_closed"),
            (b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nabc", "connection_closed"),
        ):
            with self.subTest(reason=reason, reply=reply[:60]):
                self.assertEqual(self.said(reply), ("unreachable", reason))

    def test_nothing_there_is_neither(self):
        for status in (404, 410):
            wire = io.BytesIO(b"HTTP/1.1 %d Gone\r\n\r\nabcdefghijkl" % status)
            self.connection.recv_into.side_effect = lambda buffer, size: wire.readinto(memoryview(buffer)[:size])
            with self.assertRaises(web.Absent) as gone:
                web.fetch("https://publisher.example/a", 8)
            self.assertEqual(gone.exception.http_status, status)

    def test_a_network_that_fails_is_unreachable_and_a_private_address_is_not(self):
        self.connection.sendall.side_effect = ConnectionResetError()
        self.assertEqual(self.said(), ("unreachable", "network"))
        self.connection.sendall.side_effect = ssl.SSLEOFError()
        self.assertEqual(self.said(), ("unreachable", "connection_closed"))
        for fault, reason in ((ssl.SSLCertVerificationError(), "tls"), (TimeoutError(), "timeout"), (ConnectionResetError(), "connect")):
            self.wrap.side_effect = fault
            self.assertEqual(self.said(), ("unreachable", reason))
        self.raw.connect.side_effect = ConnectionRefusedError()
        self.assertEqual(self.said(), ("unreachable", "connect"))
        self.dns.side_effect = socket.gaierror()
        self.assertEqual(self.said(), ("unreachable", "dns"))
        self.dns.side_effect = None
        self.dns.return_value = []
        self.assertEqual(self.said(), ("unreachable", "dns"))
        self.dns.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("10.0.0.1", 443))]
        self.assertEqual(self.said(), ("invalid", "target_not_public"))

    def test_the_next_address_is_tried_when_one_does_not_answer(self):
        self.dns.return_value *= 2
        self.dns.return_value[1] = (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.35", 443))
        self.raw.connect.side_effect = [TimeoutError(), None]
        wire = io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\nabc")
        self.connection.recv_into.side_effect = lambda buffer, size: wire.readinto(memoryview(buffer)[:size])
        self.assertEqual(web.fetch("https://publisher.example/a", 8), b"abc")


if __name__ == "__main__":
    unittest.main()

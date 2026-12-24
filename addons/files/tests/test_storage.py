"""No real account, cloud, network service or AAMIO home is used here."""
import contextlib
import email
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import itertools
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from aamio_files import accept_rules, files, storage, storage_http, transfer


class External(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "rapport.bin"
        self.data = os.urandom(files.LIMIT + 1)
        self.source.write_bytes(self.data)
        self.dest = self.root / "received"
        self.dest.mkdir()
        self.objects = self.root / "shared"
        self.objects.mkdir()
        os.environ["AAMIO_STORAGE_DIR"] = str(self.objects)
        self.store = storage.destination("folder", 1)
        self.offer = storage.offer(self.source, "folder")
        self.link = Mock(partner="Kari", key="K" * 43)
        self.link.describe.return_value = None
        self.link.settle.return_value = []
        self.rules = accept_rules.parse_rules(["name=rapport.bin,max-bytes=16385"], storage.LIMIT)

    def test_local_choice_and_revocation(self):
        self.assertEqual(storage.selected(), "aisense")
        self.assertEqual(storage.destination("aisense").base, "https://aisenseapi.com/services/v1/storage")
        os.environ["AAMIO_BIG_FILES_STORAGE"] = "folder"
        os.environ["AAMIO_STORAGE_PARTNER_KEY"] = self.link.key
        self.assertEqual(storage.selected(), "folder")
        self.assertTrue(storage.allowed("folder", self.link.key, False))
        self.assertFalse(storage.allowed("folder", "other", False))
        self.assertFalse(storage.allowed("aisense", self.link.key, False))
        self.assertFalse(storage.allowed("off", self.link.key, True))
        del os.environ["AAMIO_STORAGE_PARTNER_KEY"]
        self.assertFalse(storage.allowed("folder", self.link.key, False))
        with self.assertRaises(storage.StorageError):
            storage.selected("unknown")

    def test_default_upload_checks_metadata_ignores_returned_url(self):
        store = storage.destination("aisense")
        offer = dict(self.offer, provider="aisense")
        name = "19fd1234-fcba-42e1-bc41-e37fece4679a"
        blob = None

        def request(method, suffix, limit, body=None):
            nonlocal blob
            if method == "POST":
                self.assertEqual(suffix, "max_downloads/3")
                blob = body
                self.assertNotIn(self.data, blob)
                return json.dumps(dict(storage_id=name, bytes=len(blob), sha256_hash=files.digest(blob),
                                       storage_url="https://invalid.example")).encode()
            self.assertEqual((method, suffix, limit), ("GET", name + "/sha256/" + files.digest(blob), len(blob)))
            return blob

        with patch.object(store, "request", request):
            packet = storage.pack(self.source, offer, store)
            result = storage.save(offer, packet, store, self.dest)
            self.assertEqual(result["receipt"], transfer.response("saved", offer))
            self.assertEqual(Path(result["path"]).read_bytes(), self.data)
        with patch.object(store, "request", return_value=b'{"bytes":0}'), self.assertRaises(storage.StorageError):
            storage.pack(self.source, offer, store)

    def test_binary_http_upload_is_one_anonymous_file_and_webdav_is_raw(self):
        os.environ["AAMIO_STORAGE_URL"] = "https://store.example/path"
        blob = b"\x00\xff\r\n" + os.urandom(50)
        digest = files.digest(blob)
        with patch.object(storage_http.http.client, "HTTPSConnection") as connect:
            client = connect.return_value
            response = client.getresponse.return_value.__enter__.return_value
            response.status, response.length = 200, None
            response.read1.side_effect = itertools.cycle([json.dumps(dict(
                storage_id="19fd1234-fcba-42e1-bc41-e37fece4679a", bytes=len(blob), sha256_hash=digest)).encode(), b""])
            for provider in ("aisense", "custom"):
                storage.destination(provider).upload(blob, digest)
                call = client.request.call_args
                self.assertEqual(call.args[0], "POST")
                args = call.kwargs
                kind, boundary = args["headers"]["Content-Type"].split("; boundary=")
                self.assertEqual(kind, "multipart/form-data")
                self.assertRegex(boundary, r"^aamio-[a-f0-9]{32}$")
                sent = b"".join(args["body"])
                self.assertEqual(int(args["headers"]["Content-Length"]), len(sent))
                self.assertEqual(sent, b"--" + boundary.encode() + b'\r\nContent-Disposition: form-data; name="file"; '
                                 b'filename="blob.bin"\r\nContent-Type: application/octet-stream\r\n\r\n'
                                 + blob + b"\r\n--" + boundary.encode() + b"--\r\n")
            storage.destination("webdav").upload(blob, digest)
            self.assertEqual(client.request.call_args.args[0], "PUT")
            self.assertEqual(b"".join(client.request.call_args.kwargs["body"]), blob)
            self.assertEqual(client.request.call_args.kwargs["headers"]["Content-Length"], str(len(blob)))
            # The socket's timeout holds for one piece. TLS has it hold for all it is given at once, and 16 MiB take longer.
            storage.destination("webdav").upload(bytes(200000), digest)
            self.assertEqual([len(piece) for piece in client.request.call_args.kwargs["body"]], [65536] * 3 + [3392])

    def test_filesize_and_offer_validation(self):
        for size in (files.LIMIT + 1, storage.LIMIT):
            storage.inspect(dict(self.offer, size=size))
        for changes in ({"v": 3.0}, {"size": files.LIMIT}, {"size": storage.LIMIT + 1}, {"name": "../x"},
                        {"provider": "off"}, {"provider": "https://invalid.example"}, {"url": "ignored"}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                storage.inspect(dict(self.offer, **changes))
        with self.source.open("wb") as out:
            out.truncate(storage.LIMIT + 1)
        with self.assertRaises(files.Invalid):
            storage.offer(self.source, "aisense")

    def test_off_no_permission_no_acceptance_no_upload(self):
        self.link.wait.return_value = transfer.response("decline", self.offer)
        with patch("sys.stdin", io.StringIO("yes\n")) as pipe:
            for provider, grant in (("off", True), ("folder", False)):
                with self.assertRaises(transfer.Refused):
                    transfer.send_file(self.link, None, self.source, 2, provider=provider, allow_storage=grant)
            self.link.send.assert_not_called()
            self.assertEqual(pipe.tell(), 0)
        self.assertFalse(transfer.send_file(self.link, None, self.source, 2, provider="folder", allow_storage=True))
        self.assertEqual(list(self.objects.iterdir()), [])

    def test_only_explicit_permission_allows_a_storage_offer(self):
        self.link.wait.return_value = transfer.response("decline", self.offer)
        yes = ("y\n", " YES\t\r\n", "Ja\n")
        for answer in yes + ("", "\n", "yes", "n\n", "yes please\n", "j\n", "yes\0\n"):
            with self.subTest(answer=answer), patch("sys.stdin", io.StringIO(answer)), \
                    patch("sys.stdin.isatty", return_value=True), contextlib.redirect_stdout(io.StringIO()) as out:
                self.link.send.reset_mock()
                if answer in yes:
                    self.assertFalse(transfer.send_file(self.link, None, self.source, 2, provider="folder"))
                    self.link.send.assert_called_once()
                else:
                    with self.assertRaises(transfer.Refused):
                        transfer.send_file(self.link, None, self.source, 2, provider="folder")
                    self.link.send.assert_not_called()
                self.assertIn(f"Allow upload of rapport.bin via folder after Kari ({self.link.key}) accepts? [y/N] ",
                              out.getvalue())
                self.assertEqual(list(self.objects.iterdir()), [])

    def test_download_needs_a_complete_answer_and_names_the_provider(self):
        packet = storage.pack(self.source, self.offer, self.store)
        for answer in ("", "\n", "yes", "yes please\n", " YEs \r\n"):
            with self.subTest(answer=answer), patch("sys.stdin", io.StringIO(answer)), \
                    patch("sys.stdin.isatty", return_value=True), contextlib.redirect_stdout(io.StringIO()) as out:
                self.link.send.reset_mock()
                self.link.wait.side_effect = [self.offer, packet]
                ok = transfer.receive_file(self.link, None, self.dest, 5, provider="folder")
                self.assertIn("Download via folder and save this file? [y/N] ", out.getvalue())
                self.assertIn(f"Kari ({self.link.key})", out.getvalue())
                self.assertEqual(ok, answer == " YEs \r\n")
                if ok:
                    self.assertEqual((self.dest / self.source.name).read_bytes(), self.data)
                else:
                    self.link.send.assert_called_once_with(transfer.response("decline", self.offer))
                    self.assertEqual(list(self.dest.iterdir()), [])

    def test_decline_before_get(self):
        self.link.wait.return_value = self.offer
        with patch("sys.stdin.isatty", return_value=False), patch.object(storage, "destination") as choose:
            choose.side_effect = AssertionError("Storage cannot be opened before permission is established")
            for provider, grant, rules in (("off", True, self.rules), ("aisense", True, self.rules),
                                           ("folder", False, self.rules), ("folder", True, [])):
                self.assertFalse(transfer.receive_file(self.link, None, self.dest, 5, rules=rules,
                                                      provider=provider, allow_storage=grant, confirm=lambda _: "ja"))
                self.link.send.assert_called_with(transfer.response("decline", self.offer))
            choose.assert_not_called()

    def test_bad_object_and_key_tampering_and_existing_file(self):
        packet = storage.pack(self.source, self.offer, self.store)
        path = self.objects / packet["object"]
        blob = path.read_bytes()
        self.assertEqual(len(blob), len(self.data) + 40)
        self.assertNotIn(self.data, blob)
        for bad in ({"object": "../rapport.bin"}, {"object": "https://invalid.example"}, {"key": "00" * 32},
                    {"id": "00" * 16}, {"v": 1}, {"blob_sha256": "00" * 32}, {"url": "invalid"}):
            with self.subTest(fields=list(bad)), self.assertRaises(ValueError):
                storage.save(self.offer, dict(packet, **bad), self.store, self.dest)
        changed = blob[:-1] + bytes([blob[-1] ^ 1])
        path.write_bytes(changed)
        with self.assertRaises(storage.StorageError):
            storage.save(self.offer, dict(packet, blob_sha256=files.digest(changed)), self.store, self.dest)
        self.assertEqual(list(self.dest.iterdir()), [])
        path.write_bytes(blob)
        destination = self.dest / self.source.name
        destination.write_bytes(b"old")
        with self.assertRaises(files.Invalid):
            storage.save(self.offer, packet, self.store, self.dest)
        self.assertEqual(destination.read_bytes(), b"old")

    def test_changed_after_offer_never_uploads(self):
        self.source.write_bytes(b"changed")
        with self.assertRaises(files.Invalid):
            storage.pack(self.source, self.offer, self.store)
        self.assertEqual(list(self.objects.iterdir()), [])

    def test_folder_failure_hides_object_and_path(self):
        with patch.object(Path, "open", side_effect=OSError("private-object")):
            with self.assertRaises(storage.StorageError) as problem:
                storage.pack(self.source, self.offer, self.store)
        self.assertNotIn("private-object", str(problem.exception))

    def test_no_wrong_version_instruction_or_unsigned_claim(self):
        frame = transfer.response("accept", self.offer)
        entry = dict(verified=True, signed=True, encrypted=True, from_key=self.link.key, body={"data": {"files": frame}})
        for overrides in ({"encrypted": False}, {"from_key": "other"}, {"signed": False}, {"replay": True}):
            self.assertIsNone(transfer.frame_of(dict(entry, **overrides), self.link.key, ("accept",), self.offer))
        self.assertEqual(transfer.frame_of(entry, self.link.key, ("accept",), self.offer), frame)
        frame.update(v=1)
        self.assertIsNone(transfer.frame_of(entry, self.link.key, ("accept",), self.offer))

    def test_only_sealed_frame_carries_file_key(self):
        link = transfer.Link.__new__(transfer.Link)
        link.key, link.address = self.link.key, "a" * 20
        link.readers = [Mock(channel=Mock(w="b" * 20))]
        link.runtime = Mock()
        link.runtime._send.return_value = {"status": "delivered"}
        packet = storage.pack(self.source, self.offer, self.store)
        link.send(packet)
        call = link.runtime._send.call_args
        self.assertEqual(call.args[4]["files"], packet)
        self.assertEqual(call.kwargs["archived_data"], {"files": transfer.response("data", self.offer)})

    def test_only_local_endpoint_and_no_redirects_or_unbounded_reads(self):
        for url in ("http://example.org", "https://test/?auth=secret", "https://me:pass@test",
                    "https://test/../file", "http://localhost", "https://test:99999"):
            os.environ["AAMIO_STORAGE_URL"] = url
            with self.subTest(url=url), self.assertRaises(storage.StorageError):
                storage.destination("webdav")
        os.environ["AAMIO_STORAGE_AUTHORIZATION"] = "private"
        os.environ["AAMIO_STORAGE_URL"] = "https://example.org/storage"
        with patch.object(storage_http.http.client, "HTTPSConnection") as connect:
            response = connect.return_value.getresponse.return_value.__enter__.return_value
            response.status = 302
            with self.assertRaisesRegex(storage.StorageError, "HTTP 302"):
                storage.destination("custom").request("GET", "item", 12)
            connect.assert_called_once()
            response.status = 200
            response.length = None
            response.read1.return_value = bytes(13)
            with self.assertRaises(storage.StorageError):
                storage.destination("aisense").request("GET", "item", 12)
            response.read1.assert_called_once()
            self.assertNotIn("Authorization", connect.return_value.request.call_args.kwargs["headers"])

    def loopback(self, answer):
        """A store that does what answer(connection, the bytes it has, the length of the body) says, one request at a time."""
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)

        def serve():
            while True:
                try:
                    connection = server.accept()[0]
                except OSError:
                    return
                with connection, contextlib.suppress(OSError):
                    got = b""
                    while b"\r\n\r\n" not in got:
                        got += connection.recv(4096)
                    head, _, body = got.partition(b"\r\n\r\n")
                    sizes = [int(line.split(b":")[1]) for line in head.split(b"\r\n") if line.lower().startswith(b"content-length:")]
                    answer(connection, body, sizes[0] if sizes else 0)

        threading.Thread(target=serve, daemon=True).start()
        os.environ["AAMIO_STORAGE_URL"] = "http://127.0.0.1:%d/store" % server.getsockname()[1]

    def test_a_slow_line_has_its_time_and_a_silent_store_is_given_up(self):
        self.assertEqual([storage.seconds_for(n) for n in (1, 6, 60, 180, 3600)], [1, 5, 50, 150, 150])
        blob = os.urandom(1 << 20)

        def slow_up(connection, body, length):
            # More than the system holds, so the sender is kept waiting, and then an answer that takes longer than silence may.
            got = len(body)
            while got < length:
                got += len(connection.recv(1 << 16))
                time.sleep(0.005)
            time.sleep(0.9)
            connection.sendall(b"HTTP/1.1 201 Created\r\nContent-Length: 0\r\n\r\n")

        def slow_down(connection, body, length):
            connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(blob))
            for at in range(0, len(blob), 1 << 16):
                connection.sendall(blob[at:at + (1 << 16)])
                time.sleep(0.06)

        def stops(connection, body, length):
            connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(blob) + blob[:1000])
            time.sleep(1)

        def drips(connection, body, length):
            connection.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            while True:
                connection.sendall(b"x")
                time.sleep(0.05)

        with patch.object(storage_http, "IDLE", 0.5):
            self.loopback(slow_up)
            self.assertRegex(storage.destination("webdav", 20).upload(bytes(1 << 23), ""), "^[0-9a-f]{32}$")
            self.loopback(slow_down)
            self.assertEqual(storage.destination("webdav", 10).download("0" * 32, "0" * 64, len(blob)), blob)
            self.loopback(stops)
            with self.assertRaisesRegex(storage.StorageError, "Nothing has come from the storage service for 0.5 s"):
                storage.destination("webdav", 10).download("0" * 32, "0" * 64, len(blob))
            self.loopback(drips)
            with self.assertRaisesRegex(storage.StorageError, "did not finish in 1 s. Raise --timeout at both ends"):
                storage.destination("webdav", 1).download("0" * 32, "0" * 64, len(blob))

    def test_the_whole_time_holds_to_the_last_step_and_a_cut_answer_is_no_answer(self):
        def slows_down(connection, body, length):
            connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 9\r\n\r\n")
            time.sleep(0.7)
            connection.sendall(b"x")
            time.sleep(1.5)

        self.loopback(slows_down)
        began = time.monotonic()
        with self.assertRaisesRegex(storage.StorageError, "did not finish in 1 s"):
            storage.destination("webdav", 1).download("0" * 32, "0" * 64, 9)
        self.assertLess(time.monotonic() - began, 1.4)

        def takes_nothing(connection, body, length):
            time.sleep(2.5)

        self.loopback(takes_nothing)
        began = time.monotonic()
        with self.assertRaisesRegex(storage.StorageError, "did not finish in 1 s"):
            storage.destination("webdav", 1).upload(bytes(1 << 24), "")
        self.assertLess(time.monotonic() - began, 1.6)
        taken = []

        def takes_slowly(method, path, body=None, headers=None):
            for piece in body:
                taken.append(len(piece))
                time.sleep(0.4)

        address, os.environ["AAMIO_STORAGE_URL"] = os.environ["AAMIO_STORAGE_URL"], "https://store.example"
        with patch.object(storage_http.http.client, "HTTPSConnection") as connect:
            connect.return_value.request.side_effect = takes_slowly
            with self.assertRaisesRegex(storage.StorageError, "did not finish in 1 s"):
                storage.destination("webdav", 1).upload(bytes(1 << 20), "")
        self.assertEqual(taken, [65536] * 3)
        os.environ["AAMIO_STORAGE_URL"] = address
        blob = b"ab"
        reply = json.dumps(dict(storage_id="19fd1234-fcba-42e1-bc41-e37fece4679a", bytes=2, sha256_hash=files.digest(blob))).encode()

        def cut(connection, body, length):
            got = len(body)
            while got < length:
                got += len(connection.recv(4096))
            connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % (len(reply) + extra) + reply)

        self.loopback(cut)
        extra = 0
        self.assertEqual(storage.destination("custom", 5).upload(blob, files.digest(blob)), "19fd1234-fcba-42e1-bc41-e37fece4679a")
        extra = 1
        with self.assertRaisesRegex(storage.StorageError, "The answer from the storage service is incomplete"):
            storage.destination("custom", 5).upload(blob, files.digest(blob))

    def test_a_store_that_refuses_is_quoted(self):
        def refuses(connection, body, length):
            got = len(body)
            while got < length:
                got += len(connection.recv(1 << 16))
            connection.sendall(b"HTTP/1.1 429 Too Many Requests\r\nContent-Length: 0\r\n\r\n")

        self.loopback(refuses)
        with self.assertRaisesRegex(storage.StorageError, "HTTP 429"):
            storage.destination("webdav").upload(os.urandom(1 << 18), "")
        # And one that is down, or hangs up without a word, is an error the transfer ends on and the partner hears of.
        self.loopback(lambda connection, body, length: None)
        for url in (os.environ["AAMIO_STORAGE_URL"], "http://127.0.0.1:9/store"):
            os.environ["AAMIO_STORAGE_URL"] = url
            for step in (lambda store: store.upload(os.urandom(1 << 18), ""), lambda store: store.download("0" * 32, "0" * 64, 9)):
                with self.assertRaisesRegex(storage.StorageError, "Could not complete the request"):
                    step(storage.destination("webdav"))

    def test_a_synced_object_may_come_late_have_its_size_first_or_be_held(self):
        packet = storage.pack(self.source, self.offer, self.store)
        path = self.objects / packet["object"]
        blob = path.read_bytes()
        saved = self.dest / self.source.name
        for first in (None, blob[:10], bytes(len(blob))):
            with self.subTest(first=None if first is None else len(first)):
                path.unlink()
                if first is not None:
                    path.write_bytes(first)
                later = threading.Timer(0.3, path.write_bytes, (blob,))
                later.start()
                storage.save(self.offer, packet, self.store, self.dest)
                later.join()
                self.assertEqual(saved.read_bytes(), self.data)
                saved.unlink()
        held, opened = [PermissionError(13, "held"), PermissionError(13, "held")], os.open

        def open_held(target, *rest, **more):
            if Path(target) == path and held:
                raise held.pop()
            return opened(target, *rest, **more)

        with patch.object(os, "open", open_held):
            storage.save(self.offer, packet, self.store, self.dest)
        self.assertEqual((saved.read_bytes(), held), (self.data, []))
        path.unlink()
        with self.assertRaisesRegex(storage.StorageError, "was not fully synced after 1 s"):
            storage.save(self.offer, packet, self.store, self.dest)

    def test_a_folder_that_filled_up_keeps_no_part_of_the_object(self):
        with patch.object(os, "fsync", side_effect=OSError(28, "full")), self.assertRaises(storage.StorageError):
            storage.pack(self.source, self.offer, self.store)
        self.assertEqual(list(self.objects.iterdir()), [])

    def test_the_inbox_is_renewed_before_a_message_whose_answer_takes_its_time(self):
        calls = []
        self.link.send.side_effect = lambda frame: calls.append(frame["kind"])
        self.link.keep_inbox.side_effect = lambda: calls.append("inbox")
        self.link.wait.side_effect = [transfer.response("accept", self.offer), transfer.response("saved", self.offer)]
        with patch.object(storage, "offer", return_value=self.offer):
            self.assertTrue(transfer.send_file(self.link, None, self.source, 2, provider="folder", allow_storage=True))
        self.assertEqual(calls, ["offer", "inbox", "data"])
        packet = self.link.send.call_args.args[0]
        calls.clear()
        self.link.wait.side_effect = [self.offer, packet]
        self.assertTrue(transfer.receive_file(self.link, None, self.dest, 5, rules=self.rules, provider="folder", allow_storage=True))
        self.assertEqual(calls, ["inbox", "accept", "saved"])

    def test_the_same_file_offered_again_is_confirmed_without_a_new_upload(self):
        saved = self.dest / self.source.name
        for content in (bytes([self.data[0] ^ 1]) + self.data[1:], self.data + b"x", self.data[:-1], b""):
            saved.write_bytes(content)
            self.assertIsNone(storage.already(self.offer, self.dest))
        saved.unlink()
        self.assertIsNone(storage.already(self.offer, self.dest))
        saved.mkdir()
        self.assertIsNone(storage.already(self.offer, self.dest))
        saved.rmdir()
        saved.write_bytes(self.data)
        sent, told = [], io.StringIO()
        self.link.send.side_effect = sent.append
        self.link.wait.return_value = self.offer
        receive = dict(provider="folder", allow_storage=True)
        with patch.object(storage, "save") as save, contextlib.redirect_stdout(told):
            self.assertTrue(transfer.receive_file(self.link, None, self.dest, 5, rules=self.rules, **receive))
        save.assert_not_called()
        self.assertEqual(sent, [transfer.response("saved", self.offer)])
        self.assertIn("The file was already here, and is checked", told.getvalue())
        self.assertNotRegex(told.getvalue(), "External storage|Shared folder")
        # The owner is asked about what it is, and a no, or a rule that does not fit, says nothing of the file being here.
        asked = []
        sent.clear()
        with patch("sys.stdin.isatty", return_value=True):
            self.assertFalse(transfer.receive_file(self.link, None, self.dest, 5, confirm=lambda q: asked.append(q) or "nei", **receive))
        self.assertEqual(asked, ["The same file is already here. Send a receipt to Kari? [y/N] "])
        other = accept_rules.parse_rules(["name=other.bin"])
        self.assertFalse(transfer.receive_file(self.link, None, self.dest, 5, rules=other, **receive))
        self.assertEqual(sent, [transfer.response("decline", self.offer)] * 2)
        sent.clear()
        with patch("sys.stdin", io.StringIO("Y\n")), patch("sys.stdin.isatty", return_value=True), \
                patch.object(storage, "save") as save, contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(transfer.receive_file(self.link, None, self.dest, 5, **receive))
        self.assertEqual(sent, [transfer.response("saved", self.offer)])
        save.assert_not_called()
        # And the sender takes that answer to a large offer, with nothing uploaded, and not to a small one.
        self.link.wait.return_value = transfer.response("saved", self.offer)
        log = Mock()
        with patch.object(storage, "offer", return_value=self.offer), patch.object(storage, "pack") as pack:
            self.assertTrue(transfer.send_file(self.link, None, self.source, 2, log=log, **receive))
        pack.assert_not_called()
        self.assertEqual([call.args[0] for call in log.event.call_args_list], ["offer_sent", "saved_receipt"])
        self.assertEqual(self.link.wait.call_args.args[0], ("accept", "decline", "saved"))
        self.link.wait.side_effect = transfer.TimedOut("Timed out.")
        small = self.root / "small.bin"
        small.write_bytes(b"x")
        with self.assertRaises(transfer.TimedOut):
            transfer.send_file(self.link, Mock(call=Mock(return_value=dict(self.offer, v=1))), small, 2)
        self.assertEqual(self.link.wait.call_args.args[0], ("accept", "decline"))
        self.link.wait.side_effect = [transfer.response("accept", self.offer), transfer.TimedOut("Timed out.")]
        with patch.object(storage, "offer", return_value=self.offer), self.assertRaisesRegex(
                transfer.TransferError, "Saving is not confirmed. Timed out. Send the same file again while Kari is receiving."):
            transfer.send_file(self.link, None, self.source, 2, **receive)

    def test_a_large_file_whose_name_is_taken_is_declined_before_the_upload(self):
        saved = self.dest / self.source.name
        other = self.data[:-1] + bytes([self.data[-1] ^ 1])
        saved.write_bytes(other)
        sent, told, nobody = [], io.StringIO(), Mock()
        self.link.send.side_effect = sent.append
        self.link.wait.return_value = self.offer
        for given in (dict(rules=self.rules), dict(confirm=nobody)):
            with patch("sys.stdin.isatty", return_value=True), patch.object(storage, "save") as save, contextlib.redirect_stdout(told):
                self.assertFalse(transfer.receive_file(self.link, None, self.dest, 5, provider="folder", allow_storage=True, **given))
            save.assert_not_called()
        nobody.assert_not_called()
        self.assertEqual(sent, [transfer.response("decline", self.offer)] * 2)
        self.assertEqual(told.getvalue().count("the receiving folder has another file named rapport.bin"), 2)
        self.assertNotRegex(told.getvalue(), "External storage|Shared folder")
        self.assertEqual((saved.read_bytes(), list(self.objects.iterdir())), (other, []))

    def test_the_terminal_says_what_stopped_a_large_file(self):
        self.link.wait.side_effect = transfer.TimedOut("Timed out.")
        with self.assertRaisesRegex(transfer.TransferError, "^Timed out. If Kari has an older aamio-files, it does not take"):
            transfer.send_file(self.link, None, self.source, 2, provider="folder", allow_storage=True)
        with self.assertRaisesRegex(transfer.Refused, "larger than 16 KiB, and external storage is off"):
            transfer.send_file(self.link, None, self.source, 2, provider="off", allow_storage=True)
        small = self.root / "small.bin"
        small.write_bytes(b"x")
        with self.assertRaisesRegex(transfer.TimedOut, "^Timed out.$"):
            transfer.send_file(self.link, Mock(call=Mock(return_value=dict(self.offer, v=1))), small, 2, provider="folder")
        odd = self.root / "a (1).bin"
        odd.write_bytes(self.data)
        with self.assertRaisesRegex(transfer.Refused, "^Use a short filename"):
            transfer.send_file(self.link, None, odd, 2, provider="folder", allow_storage=True)
        with self.source.open("wb") as out:
            out.truncate(storage.LIMIT + 1)
        with self.assertRaisesRegex(transfer.Refused, "^Select a regular file of at most 16777216 bytes"):
            transfer.send_file(self.link, None, self.source, 2, provider="folder", allow_storage=True)
        self.link.wait.side_effect = [dict(self.offer, provider="webdav")]
        told = io.StringIO()
        with contextlib.redirect_stderr(told):
            self.assertFalse(transfer.receive_file(self.link, None, self.dest, 5, rules=self.rules, provider="folder", allow_storage=True))
        self.assertIn("Kari offers the file through webdav, and folder is chosen here.", told.getvalue())


class Deletion(unittest.TestCase):
    """The sender deletes what it uploaded, against an API on loopback that answers as AiSense Storage does."""
    owner = "Basic b3duZXI6cGFzcw=="

    def setUp(self):
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "rapport.bin"
        self.data = os.urandom(files.LIMIT + 1)
        self.source.write_bytes(self.data)
        self.objects, self.seen, self.tokens = {}, [], {}
        # What the upload adds to its answer, and what a deletion is answered with when it is not deleted as it should.
        self.given = lambda name: {"delete_token": self.tokens[name], "delete_url": "https://invalid.example/elsewhere"}
        self.other_answer = None
        test = self

        class Api(BaseHTTPRequestHandler):
            def answer(self, status, body=b"", kind="application/json"):
                self.send_response(status)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                test.seen.append(("GET", self.path, self.headers))
                name, _, digest = self.path.removeprefix("/store/").partition("/sha256/")
                blob = test.objects.get(name)
                found = blob is not None and files.digest(blob) == digest
                self.answer(*((200, blob) if found else (404, b'{"error":"Storage id unknown"}')))

            def do_POST(self):
                test.seen.append(("POST", self.path, self.headers))
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path == "/store/max_downloads/3":
                    form = email.message_from_bytes(b"Content-Type: " + self.headers["Content-Type"].encode() + b"\r\n\r\n" + body)
                    blob = form.get_payload()[0].get_payload(decode=True)
                    name = "19fd1234-fcba-42e1-bc41-%012x" % len(test.tokens)
                    test.objects[name], test.tokens[name] = blob, os.urandom(32).hex()
                    return self.answer(200, json.dumps(dict(storage_id=name, bytes=len(blob), sha256_hash=files.digest(blob),
                                                            **test.given(name))).encode())
                name = self.path.removeprefix("/store/").removesuffix("/delete")
                if test.other_answer:
                    return test.other_answer(self, name)
                if self.path != f"/store/{name}/delete" or body or self.headers["Authorization"] != "Bearer " + test.tokens.get(name, "?"):
                    return self.answer(403, b'{"error":"The delete_token does not belong to this id"}')
                test.objects.pop(name, None)
                self.answer(200, json.dumps(dict(ok=True, id=name, deleted=True)).encode())

            def log_message(self, *_):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Api)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = "http://127.0.0.1:%d/store" % server.server_address[1]
        os.environ["AAMIO_STORAGE_URL"] = self.url
        os.environ["AAMIO_STORAGE_AUTHORIZATION"] = self.owner
        default = patch.object(storage_http, "AISENSE", self.url)
        default.start()
        self.addCleanup(default.stop)

    def send(self, last, provider="aisense", fetches=True, decision="accept"):
        """One send_file, with a partner that answers decision to the offer, fetches the object and answers last."""
        link = Mock(partner="Kari", key="K" * 43)
        link.settle.return_value = []
        self.frames = []
        link.send.side_effect = self.frames.append

        def wait(kinds, seconds, offer):
            if "accept" in kinds:
                return transfer.response(decision, offer)
            if fetches:
                got = tempfile.mkdtemp(dir=self.root)
                storage.save(offer, self.frames[-1], storage.destination(provider), Path(got))
                self.assertEqual(Path(got, "rapport.bin").read_bytes(), self.data)
            if isinstance(last, BaseException):
                raise last
            return transfer.response(last, offer)

        link.wait.side_effect = wait
        self.log, self.out, self.err = Mock(), io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            return transfer.send_file(link, None, self.source, 20, log=self.log, provider=provider, allow_storage=True)

    def events(self):
        return [call.args[0] for call in self.log.event.call_args_list]

    def deletions(self):
        return [(path, headers) for method, path, headers in self.seen if path.endswith("/delete")]

    def no_token_is_told(self):
        """The token is for the sender's process and the store, and nothing else gets it."""
        told = self.out.getvalue() + self.err.getvalue() + json.dumps(self.frames) + repr(self.log.mock_calls)
        for token in self.tokens.values():
            self.assertNotIn(token, told)

    def nothing_is_said(self):
        """The owner cleans up, so the outcome is the last there is, and no word of a deletion."""
        self.assertEqual((self.events()[-1], self.err.getvalue()), ("saved_receipt", ""))
        self.assertNotIn("The encrypted file", self.out.getvalue())

    def test_the_encrypted_file_is_deleted_when_the_partner_has_answered(self):
        for provider in ("aisense", "custom"):
            for last in ("saved", "failed"):
                with self.subTest(provider=provider, last=last):
                    self.seen.clear()
                    if last == "saved":
                        self.assertTrue(self.send(last, provider))
                        self.assertRegex(self.out.getvalue(), "(?s)Received by Kari: .*\nThe encrypted file is deleted from the storage service.\n$")
                        self.assertEqual(self.events()[-2:], ["saved_receipt", "object_deleted"])
                    else:
                        with self.assertRaisesRegex(transfer.TransferError, "could not save and check the file"):
                            self.send(last, provider)
                        self.assertIn("The encrypted file is deleted from the storage service.\n", self.out.getvalue())
                        self.assertEqual(self.events()[-2:], ["failed_by_peer", "object_deleted"])
                    name = self.frames[-1]["object"]
                    self.assertEqual([(method, path) for method, path, _ in self.seen], [
                        ("POST", "/store/max_downloads/3"), ("GET", f"/store/{name}/sha256/{self.frames[-1]['blob_sha256']}"),
                        ("POST", f"/store/{name}/delete")])
                    self.assertEqual(self.objects, {})
                    # The token takes the place of the owner's own authorization for the deletion, and of nothing else.
                    given = [headers.get_all("Authorization") for _, _, headers in self.seen]
                    own = [self.owner] if provider == "custom" else None
                    self.assertEqual(given, [own, own, ["Bearer " + self.tokens[name]]])
                    asked = self.deletions()[0][1]
                    self.assertEqual((asked["Content-Length"], asked["Content-Type"], self.err.getvalue()), ("0", None, ""))
                    self.no_token_is_told()

    def test_without_an_answer_or_in_a_store_of_the_owners_it_is_left(self):
        # The partner may still be fetching it, and a file that arrives unconfirmed is better than one that does not.
        for last in (transfer.TimedOut("Timed out."), transfer.ChannelGone("gone"), KeyboardInterrupt()):
            with self.subTest(last=type(last).__name__), self.assertRaises((transfer.TransferError, KeyboardInterrupt)):
                self.send(last)
            self.assertEqual((self.deletions(), len(self.objects)), ([], 1))
            self.assertEqual(self.events()[-1], "data_sent")
            self.objects.clear()
        for decision in ("decline", "saved"):
            self.seen.clear()
            self.assertEqual(self.send("saved", decision=decision), decision == "saved")
            self.assertEqual(self.seen, [])
        shared = self.root / "shared"
        shared.mkdir()
        os.environ["AAMIO_STORAGE_DIR"] = str(shared)
        self.assertTrue(self.send("saved", "folder"))
        self.assertEqual([path.name for path in shared.iterdir()], [self.frames[-1]["object"]])
        self.nothing_is_said()
        with patch.object(storage_http.Store, "request", return_value=b"") as request:
            self.assertTrue(self.send("saved", "webdav", fetches=False))
        self.assertEqual([call.args[0] for call in request.call_args_list], ["PUT"])
        self.nothing_is_said()

    def test_a_deletion_that_is_not_confirmed_changes_nothing(self):
        done = threading.Event()
        self.addCleanup(done.set)

        def hangs(api, name):
            done.wait(30)

        def breaks(api, name):
            # The copy is gone and the word of it is lost, so nobody here knows: it must not be said to be there.
            self.objects.pop(name)
            api.connection.close()

        def says(body, status=200):
            return lambda api, name: api.answer(status, body.replace("NAME", name).encode())

        unconfirmed = "The storage service did not confirm the deletion."
        for other, why in (
                (says('{"error":"no"}', 403), "The storage service answered with HTTP 403."),
                (says("", 500), "The storage service answered with HTTP 500."),
                (lambda api, name: (api.send_response(302), api.send_header("Location", self.url), api.end_headers()),
                 "The storage service answered with HTTP 302."),
                (says("<html>Welcome</html>"), unconfirmed), (says("", 204), unconfirmed), (says("[true]"), unconfirmed),
                (says('{"ok":true,"id":"NAME","deleted":false}'), unconfirmed), (says('{"ok":true,"deleted":true}'), unconfirmed),
                (says('{"ok":true,"id":"x","deleted":true}'), unconfirmed), (says('{"ok":true,"id":"NAME","deleted":1}'), unconfirmed),
                (says('{"ok":false,"id":"NAME","deleted":true}'), unconfirmed), (says('{"ok":null,"id":"NAME","deleted":true}'), unconfirmed),
                (lambda api, name: api.connection.close(), "Could not complete the request to the storage service."),
                (breaks, "Could not complete the request to the storage service."),
                (hangs, "The storage service did not answer in 0.4 s.")):
            with self.subTest(why=why), patch.object(storage_http, "DELETING", 0.4 if other is hangs else storage_http.DELETING):
                self.other_answer = other
                self.assertTrue(self.send("saved"))
                self.assertEqual(self.err.getvalue(), f"Deletion of the encrypted file was not confirmed. {why} "
                                                      "The copy may remain until it expires.\n")
                self.assertRegex(self.out.getvalue(), "\nReceived by Kari: .*\n$")
                self.assertEqual(self.log.event.call_args.args, ("deletion_unconfirmed",))
                self.assertEqual(self.log.event.call_args.kwargs, {"detail": why})
                self.assertEqual((len(self.deletions()), len(self.objects)), (1, 0 if other is breaks else 1))
                self.no_token_is_told()
                self.seen.clear()
                self.objects.clear()

    def test_a_confirmation_need_not_say_ok(self):
        self.other_answer = lambda api, name: api.answer(200, json.dumps(dict(id=name, deleted=True)).encode())
        self.assertTrue(self.send("saved", "custom"))
        self.assertEqual((self.events()[-1], self.err.getvalue()), ("object_deleted", ""))

    def test_only_a_token_as_the_store_makes_them_is_sent(self):
        good, given = "ab" * 32, self.given
        for token in (None, "", good[:-1], good + "0", good.upper(), "g" * 64, good + "\n", good + "\r\nX-Other: 1", 5, [good]):
            with self.subTest(token=token):
                self.given = lambda name: {"delete_token": token}
                self.assertTrue(self.send("saved"))
                self.assertEqual(self.err.getvalue(), "Deletion of the encrypted file was not confirmed. The storage service "
                                                      "gave no token to delete it with. The copy may remain until it expires.\n")
        self.given = lambda name: {}
        self.assertTrue(self.send("saved"))
        self.assertIn("gave no token to delete it with", self.err.getvalue())
        self.assertEqual(self.deletions(), [])
        # What another process uploaded is not deleted from here, whatever its name is.
        with self.assertRaisesRegex(storage.StorageError, "gave no token"):
            storage.destination("aisense").delete(next(iter(self.objects)))
        # And a token is used once.
        self.given, store = given, storage.destination("aisense")
        name = store.upload(self.data, files.digest(self.data))
        self.assertTrue(store.delete(name))
        with self.assertRaisesRegex(storage.StorageError, "gave no token"):
            store.delete(name)
        self.assertEqual(len(self.deletions()), 1)

import base64
from contextlib import redirect_stderr, redirect_stdout
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import math
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
if os.environ.get("AA_FILES_INSTALLED") != "1":
    sys.path.insert(0, str(ROOT / "python" / "src"))
    sys.path.insert(0, str(ROOT))
from aamio_files import accept_rules, files
if os.environ.get("AA_FILES_INSTALLED") == "1":
    from importlib.metadata import distribution
    if not Path(files.__file__).samefile(distribution("aamio-files").locate_file("aamio_files/files.py")):
        raise ImportError("The wheel test imported aamio_files from another directory")
from aamio_files.process import handle
from aamio_files.transfer import (SMALL_CONTENT, SMALL_LEAST, CarriedLink, ChannelGone, Link, Refused, TransferError, Unconfirmed,
                                  _accepts, _ask_line, carried_size, main, receive_file, send_file, spoken)
from aamio_files.translog import TransferLog
from types import SimpleNamespace
from unittest.mock import ANY, Mock, patch


class FileTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "måling.csv"
        self.dest = self.root / "recv"
        self.dest.mkdir()
        self.source.write_bytes(b"a,b\n1,2\n")
        self.offer = files.offer(self.source)
        self.packet = files.pack(self.source, self.offer)

    def test_empty_binary_and_max_size(self):
        for content in (b"", bytes(range(256)), b"z" * files.LIMIT):
            self.source.write_bytes(content)
            agreement = files.offer(self.source)
            data = files.pack(self.source, agreement)
            result = files.store(agreement, data, self.dest)
            self.assertEqual(Path(result["path"]).read_bytes(), content)
            self.assertEqual(result["receipt"], files.control("saved", agreement))
            self.assertEqual(hashlib.sha256(content).hexdigest(), agreement["sha256"])
            Path(result["path"]).unlink()

    def test_oversize(self):
        self.source.write_bytes(b"x" * (files.LIMIT + 1))
        with self.assertRaises(files.Invalid):
            files.offer(self.source)

    def test_a_folder_is_not_a_file_to_send(self):
        # Windows does not open a folder as a file, and says so itself. Elsewhere it opens, and the refusal is this one,
        # as in the Node and PHP editions. Up to 0.5.0 it was "[Errno 21] Is a directory: 3" there.
        expected = PermissionError if os.name == "nt" else files.Invalid
        held = len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None
        with self.assertRaises(expected) as refused:
            files.offer(self.dest)
        if os.name != "nt":
            self.assertEqual((refused.exception.reason, str(refused.exception)),
                             ("file_limit", "Select a regular file of at most 16384 bytes."))
        if held is not None:
            self.assertEqual(len(os.listdir("/proc/self/fd")), held)

    def test_the_limit_is_the_16_kib_both_sides_promise(self):
        # In numbers, not files.LIMIT: a version with another limit would offer what
        # a receiver refuses, or refuse what a sender offers, and the messages say 16384.
        promised = 16 * 1024
        self.source.write_bytes(b"x" * promised)
        largest = files.offer(self.source)
        self.assertEqual(largest["size"], promised)
        self.assertEqual(files.inspect(dict(largest)), largest)
        self.source.write_bytes(b"x" * (promised + 1))
        with self.assertRaises(files.Invalid) as refused:
            files.offer(self.source)
        self.assertEqual(refused.exception.reason, "file_limit")
        with self.assertRaises(files.Invalid) as refused:
            files.inspect(dict(largest, size=promised + 1))
        self.assertEqual(refused.exception.reason, "invalid_offer")

    def test_changed_after_offer(self):
        self.source.write_bytes(b"changed!")
        with self.assertRaises(files.Invalid):
            files.pack(self.source, self.offer)

    def test_identical_repeat_and_existing_file(self):
        first = files.store(self.offer, self.packet, self.dest)
        self.assertEqual(files.store(self.offer, self.packet, self.dest), first)
        out = Path(first["path"])
        out.write_bytes(b"existing")
        with self.assertRaises(files.Invalid):
            files.store(self.offer, self.packet, self.dest)
        self.assertEqual(out.read_bytes(), b"existing")
        self.assertEqual(list(self.dest.iterdir()), [out])

    def test_bad_packet_never_visible(self):
        for changes in ({"base64": base64.b64encode(b"00000000").decode()}, {"base64": "!!!!!"},
                        {"id":"0"*32}, {"kind":"accept"}, {"v":True}, {"sha256":"f"*64}):
            with self.subTest(changes=changes), self.assertRaises(files.Invalid):
                files.store(self.offer, dict(self.packet, **changes), self.dest)
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_names_and_metadata(self):
        for name in ("../x", r"..\x", "C:log", ".hidden", "NUL.txt", "COM1", "LPT¹.txt", "x. ", "ab\ncd", "/x"):
            with self.subTest(name=name), self.assertRaises(files.Invalid):
                files.inspect(dict(self.offer, name=name))
        for changes in ({"extra":"x"}, {"size":True}, {"v":2}, {"id":"x"}, {"size":-1}):
            with self.assertRaises(files.Invalid):
                files.inspect(dict(self.offer, **changes))

    def test_manifest_and_contract(self):
        manifest = (ROOT / "aamio-addon.json").read_bytes()
        self.assertEqual(manifest, (ROOT / "python/src/aamio_files/aamio-addon.json").read_bytes())
        for version in (1, 3):
            self.assertTrue(handle({"aamio_addon":version, "kind":"probe"})["is_error"])
        req = {"aamio_addon":2, "kind":"tool", "name":"aamio_addon_files_inspect",
               "arguments":{"offer": json.dumps(self.offer)}}
        self.assertEqual(handle(req)["result"], self.offer)
        self.assertTrue(handle(dict(req, name="aamio_addon_files_save"))["is_error"])

    def test_link_checks_peer_sealing_signature_and_transfer(self):
        class FakeRuntime:
            peers = {}
            def partner_by_key(self, key):
                return None
            def partner_by_name(self, name):
                return {"key":"peer", "name":name}
            def _bound_partner(self, key):
                return None
            def home_file(self_, filename):
                return self.root / filename
            def _bind_settled(self_, address, key):
                self_.peers[address] = key
            def save_state(self_):
                self_.saved = True
        runtime = FakeRuntime()
        runtime.peers = {}
        link = Link(runtime, "PC", SimpleNamespace(label="inbox", w="a"*20, after=0, instance="test"), 10)
        ok = files.control("accept", self.offer)
        good = dict(verified=True, encrypted=True, signed=True, replay=False,
                    from_key="peer", body={"reply_to":"b"*20, "data":{"files":ok}})
        for changed in ({"verified":False},{"encrypted":False},{"signed":False},{"replay":True},
                        {"from_key":"other"},{"body":{"data":{"files":dict(ok, id="1"*32)}}}):
            link.pending.append(dict(good, **changed))
        link.pending.append(good)
        self.assertIs(link.wait(("accept",), 10, self.offer), ok)
        self.assertFalse(link.pending)
        self.assertEqual(link.address, "b"*20)
        self.assertEqual(runtime.peers, {"b"*20: "peer"})
        self.assertIs(runtime.saved, True)

    def test_a_reply_address_in_the_partner_s_signed_offer_is_kept_for_the_next_send(self):
        """Finding 19 of the field round of 10 December 2026: Grok received a file with receive --open-channel and then
        sent one back with send --reply-to, to the address the signed offer named. It was refused here, since that
        address was bound to the partner only by aamio read, which receive never ran. A verified frame from the partner
        binds the address it names to the partner's key and the binding is written down, as a read does; an address
        another key holds is not rebound, and an unverified frame binds nothing."""
        from aamio.runtime import Runtime

        home = self.root / "home"
        kari = Runtime(home=str(self.root / "kari"), host="http://127.0.0.1:9", archive=False)
        self.addCleanup(kari.close)
        rt = Runtime(home=str(home), host="http://127.0.0.1:9", archive=False)
        try:
            rt.partner_add("Kari", kari.keys.public)
            channel = SimpleNamespace(label="files-1", w="a" * 20, after=0, instance="test")
            offer = dict(seq=2, verified=True, encrypted=True, signed=True, replay=False, from_key=kari.keys.public,
                         body={"reply_to": "b" * 20, "data": {"files": self.offer}})
            link = Link(rt, "Kari", channel, 10)
            # Unverified first: it is passed over, and binds nothing.
            link.pending.append(dict(offer, seq=1, verified=False, body=dict(offer["body"], reply_to="c" * 20)))
            link.pending.append(offer)
            self.assertEqual(link.wait(("offer",), 10), self.offer)
            self.assertNotIn("c" * 20, rt.peers)
        finally:
            rt.close()
        # A new process on the same home, as send is: the address is known to be the partner's.
        rt = Runtime(home=str(home), host="http://127.0.0.1:9", archive=False)
        try:
            self.assertEqual(rt.peers.get("b" * 20), kari.keys.public)
            self.assertEqual(Link(rt, "Kari", channel, 10, "b" * 20).address, "b" * 20)
            # An address bound to another key keeps its binding, and that frame is passed over as before.
            rt.peers["d" * 20] = "someone-else"
            link = Link(rt, "Kari", channel, 10)
            link.pending.append(dict(offer, seq=3, body=dict(offer["body"], reply_to="d" * 20)))
            link.pending.append(dict(offer, seq=4, body=dict(offer["body"], reply_to="d" * 20)))
            link.pending.append(dict(offer, seq=5))
            said = io.StringIO()
            with redirect_stderr(said):
                self.assertEqual(link.wait(("offer",), 10), self.offer)
            self.assertEqual((rt.peers["d" * 20], link.address), ("someone-else", "b" * 20))
            # And it is said, once for the address: bindings are kept from one command to the next now, so a frame
            # passed over for one is no longer rare, and the receiver waited on without a word (the release check of
            # 11 December 2026).
            self.assertEqual(len(said.getvalue().splitlines()), 1)
            self.assertIn("Skipped a message from Kari", said.getvalue())
            self.assertIn("d" * 20, said.getvalue())
            self.assertIn("bound to another key", said.getvalue())
        finally:
            rt.close()

    def test_a_home_that_cannot_write_the_reply_address_down_still_takes_the_offer(self):
        """The release check of 11 December 2026, point 2 of the list: the save that writes the binding down was let
        fail, and the offer went with it, where the same home took the file before the binding was kept. Writing the
        address down serves the next command, not this transfer: a save that fails is said, with what binds the address
        instead, and the frame is taken. The binding stays in this process, and nothing says it was written."""
        class FakeRuntime:
            def partner_by_key(self, key):
                return None
            def partner_by_name(self, name):
                return {"key": "peer", "name": name}
            def _bound_partner(self, key):
                return None
            def home_file(self_, filename):
                return self.root / filename
            def _bind_settled(self_, address, key):
                self_.peers[address] = key
            def save_state(self_):
                self_.tried += 1
                raise PermissionError(13, "Access is denied", "state.json")
        runtime = FakeRuntime()
        runtime.peers, runtime.tried = {}, 0
        link = Link(runtime, "PC", SimpleNamespace(label="inbox", w="a" * 20, after=0, instance="test"), 10)
        ok = files.control("accept", self.offer)
        frame = dict(verified=True, encrypted=True, signed=True, replay=False, from_key="peer",
                     body={"reply_to": "b" * 20, "data": {"files": ok}})
        link.pending.append(frame)
        link.pending.append(dict(frame))
        said = io.StringIO()
        with redirect_stderr(said):
            self.assertIs(link.wait(("accept",), 10, self.offer), ok)
            # The same address again, in the next frame: bound here already, so no second try and no second line.
            self.assertIs(link.wait(("accept",), 10, self.offer), ok)
        self.assertEqual((link.address, runtime.peers, runtime.tried), ("b" * 20, {"b" * 20: "peer"}, 1))
        self.assertEqual(len(said.getvalue().splitlines()), 1)
        self.assertIn("The reply address from PC is not saved in this home", said.getvalue())
        self.assertIn("Access is denied", said.getvalue())
        self.assertIn("aamio read", said.getvalue())

    def test_unconfirmed_storage(self):
        link = Mock(partner="Kari")
        link.wait.side_effect = [files.control("accept", self.offer), TransferError("timed out")]
        addon = Mock()
        addon.call.side_effect = [self.offer, self.packet]
        with self.assertRaisesRegex(TransferError, "Saving is not confirmed"):
            send_file(link, addon, self.source, 1)

    def test_presence_during_long_offer_wait(self):
        from aamio.runtime import PRESENCE_TTL, Runtime

        for label, kind, expected_renewals in (("inbox", "offer", 2),
                                                ("poke-test", "offer", 0),
                                                ("inbox", "saved", 0)):
            with self.subTest(label=label, kind=kind):
                rt = Mock()
                rt.partner_by_key.return_value = {"key": "peer", "name": "Kari"}
                rt._bound_partner.return_value = None
                rt.home_file.side_effect = lambda name: self.root / name
                channel = SimpleNamespace(label=label, w="a"*20, read_key="local",
                                          after=0, instance="test", created_at=1)
                rt.channels = {"inbox": channel}
                rt.ensure_inbox.return_value = channel
                rt.tags = []
                rt.keys.public = "k" * 43
                rt.presence_failed = False
                rt.publish_presence.side_effect = lambda: Runtime.publish_presence(rt)
                now = 1000.0
                registrations = []

                def register(*args):
                    registrations.append(now)
                    return 200, {}

                def advance(seconds):
                    nonlocal now
                    now += seconds

                def read(w, key, after, wait, limit):
                    advance(wait)
                    return 200, {"messages": [], "instance": "test", "created_at": 1}

                rt.client.presence_put.side_effect = register
                rt.client.read.side_effect = read
                link = Link(rt, "Kari", channel, 135)
                with patch("time.time", side_effect=lambda: now), \
                     patch("time.monotonic", side_effect=lambda: now), \
                     patch("time.sleep", side_effect=advance):
                    Runtime.publish_presence(rt, force=True)
                    with self.assertRaisesRegex(TransferError, "Timed out"):
                        link.wait((kind,), 135)
                self.assertEqual(len(registrations) - 1, expected_renewals)
                self.assertEqual(now - registrations[-1] < PRESENCE_TTL, bool(expected_renewals))

    def test_rate_limit_and_empty_reads(self):
        rt = Mock()
        rt.peers = {}
        rt.partner_by_key.return_value = {"key":"peer", "name":"Kari"}
        rt._bound_partner.return_value = None
        rt.home_file.side_effect = lambda name: self.root / name
        channel = SimpleNamespace(label="inbox", w="a"*20, read_key="local", after=0,
                                  instance="test", created_at=1)
        rt.ensure_inbox.return_value = channel
        link = Link(rt, "Kari", channel, 10)
        frame = files.control("saved", self.offer)
        good = {"verified":True, "from":"peer", "seq":1}
        page = {"messages":[], "instance":"test", "created_at":1}
        rt.client.read.side_effect = [(429, {}), (429, {}), (200, page), (200, dict(page, messages=[good]))]
        rt._read_entry.return_value = dict(verified=True, encrypted=True, signed=True, from_key="peer",
                                           body={"reply_to":"b"*20, "data":{"files":frame}})
        with patch("aamio_files.transfer.time.sleep") as pause:
            self.assertEqual(link.wait(("saved",), 10, self.offer), frame)
        self.assertEqual([x.args[0] for x in pause.call_args_list], [0.5, 1.0, 0.25])
        self.assertEqual(channel.after, 0)


def a_channel(w, label="inbox"):
    return SimpleNamespace(label=label, w=w, read_key="read-" + w, after=0, instance="i-" + w,
                           created_at=1, expire_at=4102444800, gone=False, muted=False)


def a_page(w, *messages, **more):
    return dict({"exists": True, "messages": list(messages), "instance": "i-" + w, "created_at": 1}, **more)


def a_runtime(root, channel):
    rt = Mock()
    rt.peers = {}
    rt.partner_by_key.return_value = {"key": "peer", "name": "Kari"}
    rt._bound_partner.return_value = None
    rt.home_file.side_effect = lambda name: root / name
    rt.ensure_inbox.return_value = channel
    return rt


class Clock:
    """time.monotonic and time.sleep for a wait that must not wait: every sleep moves the clock on."""
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += max(seconds, 1.0)


class Recorder:
    def __init__(self):
        self.events = []

    def event(self, name, frame=None, **extra):
        self.events.append(name)


class TransferBase(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "måling.csv"
        self.dest = self.root / "recv"
        self.dest.mkdir()
        self.source.write_bytes(b"a,b\n1,2\n")
        self.offer = files.offer(self.source)
        self.packet = files.pack(self.source, self.offer)

    def entry(self, frame):
        return dict(seq=1, verified=True, encrypted=True, signed=True, replay=False, from_key="peer",
                    body={"reply_to": "b" * 20, "data": {"files": frame}})

    def clocked(self):
        clock = Clock()
        return patch.multiple("aamio_files.transfer.time", monotonic=clock.monotonic, sleep=clock.sleep)


class ChannelEnd(TransferBase):
    def test_a_channel_that_ended_at_the_service_ends_the_wait_and_says_what_to_do(self):
        answers = {
            "expired": (410, {"error": "Thread has expired"}),
            "swept": (200, {"exists": False, "messages": [], "next": 0, "note": "There is no thread at this address."}),
            "replaced": (200, a_page("a" * 20, created_at=2)),
            "reset": (200, a_page("a" * 20, reset={"after": 3, "newest": 0})),
            "restarted": (200, a_page("a" * 20, instance="other")),
        }
        for label, advice in (("inbox", "Start again to get a new inbox"), ("files-1", "--open-channel")):
            for name, answer in answers.items():
                with self.subTest(label=label, answer=name):
                    channel = a_channel("a" * 20, label)
                    rt = a_runtime(self.root, channel)
                    rt.client.read.return_value = answer
                    link = Link(rt, "Kari", channel, 10)
                    with self.clocked(), self.assertRaises(ChannelGone) as ended:
                        link.wait(("offer",), 10)
                    self.assertIsInstance(ended.exception, TransferError)
                    self.assertIn(channel.w, str(ended.exception))
                    self.assertIn(advice, str(ended.exception))

    def test_a_channel_just_opened_that_the_service_no_longer_has_ends_the_wait(self):
        # A channel from open_channel_with knows neither created_at nor instance before its first read,
        # so only exists says that a restart took it: the answer has no instance and created_at null.
        channel = a_channel("e" * 20, "files-9")
        channel.created_at, channel.instance = None, None
        rt = a_runtime(self.root, channel)
        rt.client.read.return_value = (200, {"w": channel.w, "exists": False, "created_at": None, "expire_at": None,
                                             "count": 0, "messages": [], "next": 0, "note": "There is no thread here."})
        link = Link(rt, "Kari", channel, 10)
        with self.clocked(), self.assertRaises(ChannelGone) as ended:
            link.wait(("offer",), 10)
        self.assertIn(channel.w, str(ended.exception))

    def test_a_channel_gone_exits_with_3_and_other_trouble_with_1(self):
        for error, code in ((ChannelGone("The channel is gone."), 3), (TransferError("Something else went wrong."), 1)):
            with self.subTest(code=code), patch("aamio_files.transfer.run", side_effect=error), \
                    redirect_stderr(io.StringIO()) as said:
                self.assertEqual(main(), code)
                self.assertIn(str(error), said.getvalue())


class Outage(TransferBase):
    """What says nothing about the channel does not end a wait: the connection broke, or something on the way answered."""
    NOTHING = (0, {"error": "no response", "detail": "RemoteDisconnected"})

    def link(self, answers, timeout=10):
        channel = a_channel("a" * 20)
        rt = a_runtime(self.root, channel)
        rt.client.read.side_effect = answers
        rt._read_entry.side_effect = lambda channel, raw: dict(self.entry(raw["frame"]), seq=raw["seq"])
        return rt, Link(rt, "Kari", channel, timeout)

    def raw(self, seq, frame):
        return {"seq": seq, "from": "peer", "verified": True, "frame": frame}

    def test_a_break_is_waited_out_with_growing_pauses_and_said_once(self):
        saved = files.control("saved", self.offer)
        rt, link = self.link([self.NOTHING, (502, "<html>"), (429, {}), self.NOTHING, (200, a_page("a" * 20)), (503, None),
                              (200, a_page("a" * 20, self.raw(1, saved)))])
        with patch("aamio_files.transfer.time.sleep") as pause, redirect_stderr(io.StringIO()) as said:
            self.assertEqual(link.wait(("saved",), 60, self.offer), saved)
        self.assertEqual([call.args[0] for call in pause.call_args_list], [0.5, 1.0, 2.0, 4.0, 0.25, 0.5])
        # Once for each stretch without an answer, and not at all for a rate limit.
        self.assertEqual(said.getvalue().splitlines(), ["No answer from aamio (no connection). Trying again.",
                                                        "No answer from aamio (HTTP 503). Trying again."])

    def test_a_break_that_lasts_ends_when_the_wait_does(self):
        rt, link = self.link(lambda *asked, **more: self.NOTHING)
        with self.clocked(), redirect_stderr(io.StringIO()) as said, \
                self.assertRaisesRegex(TransferError, "Timed out waiting for offer"):
            link.wait(("offer",), 60)
        self.assertIn(rt.client.read.call_count, range(8, 14), "asked again and again, and not in a hurry")
        self.assertEqual(said.getvalue().count("No answer from aamio"), 1)

    def test_an_answer_about_the_read_itself_still_ends_the_wait_at_once(self):
        for status in (302, 400, 401, 403, 404):
            with self.subTest(status=status):
                rt, link = self.link([(status, {"error": "no"})])
                with self.clocked(), self.assertRaisesRegex(TransferError, f"Could not read the file channel .HTTP {status}"):
                    link.wait(("offer",), 10)
                self.assertEqual(rt.client.read.call_count, 1)

    def test_a_receive_asks_until_it_knows_what_was_there_before_it_started(self):
        old = dict(self.offer, id="1" * 32)
        first, second = self.raw(1, old), self.raw(2, self.offer)
        rt, link = self.link([self.NOTHING, (502, "<html>"), (429, {}), (200, a_page("a" * 20, first, count=1)),
                              (200, a_page("a" * 20, first, second, count=2))])
        with self.clocked(), redirect_stdout(io.StringIO()) as said, redirect_stderr(io.StringIO()):
            link.start_fresh()
            self.assertEqual(link.readers[0].floor, 1)
            self.assertEqual(link.wait(("offer",), 10), self.offer)
        self.assertIn(old["id"], said.getvalue())
        rt, link = self.link(lambda *asked, **more: self.NOTHING)
        with self.clocked(), redirect_stderr(io.StringIO()), \
                self.assertRaisesRegex(TransferError, "Timed out waiting for aamio to answer"):
            link.start_fresh()

    def test_a_connection_that_is_dropped_is_such_a_break_to_the_core(self):
        # With the core's own client, since what it answers for a dropped connection is what the wait goes by.
        from aamio.client import AamioClient
        page = json.dumps(a_page("a" * 20, {"seq": 1, "from": None, "sig": None, "body": "-", "at": 1})).encode()
        asked = []

        class Service(BaseHTTPRequestHandler):
            def do_GET(self):
                asked.append(self.path)
                if len(asked) == 1:
                    self.close_connection = True  # nothing is answered
                    return
                if len(asked) == 2:
                    self.send_response(200)
                    self.send_header("Content-Length", "500")
                    self.end_headers()
                    self.wfile.write(b'{"exists": tr')  # and the rest never comes
                    self.close_connection = True
                    return
                self.send_response(502 if len(asked) == 3 else 200)
                self.send_header("Content-Length", str(len(page)))
                self.end_headers()
                self.wfile.write(page)

            def log_message(self, *words):
                pass

        server = HTTPServer(("127.0.0.1", 0), Service)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 10)
        self.addCleanup(server.shutdown)
        rt, link = self.link(None)
        with patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}):
            rt.client = AamioClient(f"http://127.0.0.1:{server.server_port}")
        with patch("aamio_files.transfer.time.sleep") as pause, redirect_stderr(io.StringIO()) as said:
            outcomes = [link.read_batch(0) for _ in range(4)]
        self.assertEqual(outcomes, ["again", "again", "again", "messages"])
        self.assertEqual([line for line in said.getvalue().splitlines() if line.startswith("No answer")],
                         ["No answer from aamio (no connection). Trying again."])
        pause.assert_not_called()


class InboxRenewal(TransferBase):
    def test_a_renewed_inbox_is_read_beside_the_old_one_until_the_old_one_ends(self):
        old, new = a_channel("a" * 20), a_channel("c" * 20)
        rt = a_runtime(self.root, old)
        current = [old]
        rt.ensure_inbox.side_effect = lambda: current[0]
        raw = {"seq": 1, "from": "peer", "verified": True}
        answers = {old.w: [(200, a_page(old.w)), (200, a_page(old.w, raw)), (410, {"error": "Thread has expired"})],
                   new.w: [(200, a_page(new.w)), (200, a_page(new.w, raw))]}

        def read(w, key, after, wait, limit):
            if w == old.w and len(answers[old.w]) == 3:
                current[0] = new  # the runtime renews the inbox after this read
            queue = answers[w]
            return queue.pop(0) if queue else (200, a_page(w))

        rt.client.read.side_effect = read
        rt._read_entry.side_effect = lambda channel, raw: self.entry(self.offer if channel is old else self.packet)
        link = Link(rt, "Kari", old, 30)
        with self.clocked(), redirect_stderr(io.StringIO()) as said:
            self.assertEqual(link.wait(("offer",), 30), self.offer)
            self.assertIs(link.channel, new)
            rt.save_json.assert_called_once_with(link.checkpoint, {"w": old.w, "instance": old.instance, "seq": 1})
            rt.publish_presence.assert_any_call(force=True)
            self.assertIn(new.w, said.getvalue())
            self.assertEqual(link.wait(("data", "cancel"), 30, self.offer), self.packet)
        self.assertEqual([reader.channel for reader in link.readers], [new])

    def test_a_channel_of_its_own_is_never_renewed(self):
        channel = a_channel("a" * 20, "files-1")
        rt = a_runtime(self.root, channel)
        rt.client.read.return_value = (200, a_page(channel.w))
        link = Link(rt, "Kari", channel, 10)
        with self.clocked(), self.assertRaisesRegex(TransferError, "Timed out"):
            link.wait(("offer",), 10)
        rt.ensure_inbox.assert_not_called()
        rt.publish_presence.assert_not_called()


class CommandBase(TransferBase):
    def cli(self, *words, runtime=None, running=("files",)):
        home = self.root / "home"
        home.mkdir(exist_ok=True)
        (home / "key").write_text("not a key", encoding="utf-8")
        rt = runtime or a_runtime(self.root, a_channel("a" * 20))
        # What the core runs in the home: the add-ons enabled there and what AAMIO_ADDONS names.
        loaded = [SimpleNamespace(NAME=name) for name in running]
        with patch.object(sys, "argv", ["aamio-files", "--home", str(home), *words]), \
                patch("aamio.addons.loaded", return_value=loaded), \
                patch("aamio.runtime.Runtime", return_value=rt) as made, \
                patch("aamio_files.transfer.receive_file", return_value=True) as received, \
                patch("aamio_files.transfer.send_file", return_value=True) as sent, \
                redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            try:
                code = main()
            except SystemExit as stop:
                code = ("usage", stop.code)
        return SimpleNamespace(code=code, runtime=rt, made=made, received=received, sent=sent,
                               out=out.getvalue(), err=err.getvalue())

    def opening(self):
        rt = a_runtime(self.root, a_channel("a" * 20))
        opened = a_channel("e" * 20, "files-9")
        rt.channels = {}

        def open_with(key, ttl, label, reply_to):
            rt.channels[opened.label] = opened
            return {"label": opened.label, "w": opened.w, "expire_at": opened.expire_at}

        rt.open_channel_with.side_effect = open_with
        return rt, opened


class Command(CommandBase):
    def test_open_channel_opens_one_for_the_partner_hands_it_over_when_asked_and_reads_it(self):
        rt, opened = self.opening()
        done = self.cli("receive", "Kari", str(self.dest), "--open-channel", "--ttl", "600",
                        "--handover-to", "d" * 20, runtime=rt)
        self.assertEqual(done.code, 0, done.err)
        rt.open_channel_with.assert_called_once_with("peer", 600, ANY, "d" * 20)
        self.assertTrue(rt.open_channel_with.call_args.args[2].startswith("files-"))
        self.assertIs(done.received.call_args.args[0].channel, opened)
        self.assertIn(opened.w, done.out)
        self.assertIn("d" * 20, done.out)
        rt.ensure_inbox.assert_not_called()
        rt.release.assert_called_once()
        rt, opened = self.opening()
        done = self.cli("receive", "Kari", str(self.dest), "--open-channel", runtime=rt)
        self.assertEqual(done.code, 0, done.err)
        rt.open_channel_with.assert_called_once_with("peer", 1800, ANY, None)
        self.assertIn("The address was not sent to anyone.", done.out)

    def test_wrong_words_stop_before_the_home_is_opened(self):
        for words in (("--channel", "poke-1", "receive", "Kari", ".", "--open-channel"),
                      ("receive", "Kari", ".", "--handover-to", "d" * 20),
                      ("receive", "Kari", ".", "--ttl", "600"),
                      ("receive", "Kari", ".", "--open-channel", "--ttl", "29"),
                      ("receive", "Kari", ".", "--open-channel", "--ttl", "3601"),
                      ("receive", "Kari", ".", "--open-channel", "--handover-to", "ikke-en-adresse"),
                      ("receive", "Kari", ".", "--accept-if", "max-bytes=100"),
                      ("receive", "Kari", ".", "--accept-if", "name=a,name=b")):
            with self.subTest(words=words):
                done = self.cli(*words)
                self.assertEqual(done.code, ("usage", 2))
                done.made.assert_not_called()

    def test_rules_reach_the_receiver_and_the_log_is_kept_only_where_log_names_a_file(self):
        done = self.cli("receive", "Kari", str(self.dest), "--accept-if", "name=m*.csv,max-bytes=100")
        self.assertEqual(done.code, 0, done.err)
        self.assertEqual(done.received.call_args.kwargs["rules"], [{"name": "m*.csv", "max-bytes": 100}])
        self.assertIsNone(done.received.call_args.kwargs["log"].path)
        path = self.root / "overforinger.jsonl"
        done = self.cli("--log", str(path), "receive", "Kari", str(self.dest))
        self.assertEqual(done.code, 0, done.err)
        self.assertEqual(done.received.call_args.kwargs["log"].path, str(path))
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["event"] for row in rows], ["start", "end"])


class AcceptRules(unittest.TestCase):
    def test_a_rule_names_a_file_or_its_hash_and_may_bound_its_size(self):
        parse = accept_rules.parse_rules
        self.assertEqual(parse(["name=rapport-*.txt,max-bytes=4096"]), [{"name": "rapport-*.txt", "max-bytes": 4096}])
        self.assertEqual(parse(["sha256=" + "AB" * 32]), [{"sha256": "ab" * 32}])
        self.assertEqual(parse(["name=måling ?.csv", "max-bytes=16384,sha256=" + "0" * 64]),
                         [{"name": "måling ?.csv"}, {"max-bytes": 16384, "sha256": "0" * 64}])
        self.assertEqual(parse([]), [])

    def test_what_is_no_rule_is_refused_before_anything_starts(self):
        for bad in ("max-bytes=4096", "name=*", "name=*?*", "name=a/b", "name=a\\b", "name=[ab].txt", "name=",
                    "name", "size=1,name=a", "name=a,name=b", "name=a,max-bytes=16385", "name=a,max-bytes=²",
                    "name=a,max-bytes=-1", "name=a,max-bytes= 5", "sha256=" + "g" * 64, "sha256=" + "a" * 63,
                    "name=a,", ""):
            with self.subTest(rule=bad), self.assertRaises(ValueError):
                accept_rules.parse_rules([bad])

    def test_one_rule_that_fits_accepts_and_every_condition_in_it_must_hold(self):
        offer = {"v": 1, "kind": "offer", "id": "1" * 32, "name": "rapport-1.txt", "size": 100, "sha256": "a" * 64}

        def decide(*rules):
            return accept_rules.decide(accept_rules.parse_rules(list(rules)), offer)

        self.assertEqual(decide("name=rapport-*.txt"), (True, "rule 1 fits"))
        self.assertEqual(decide("name=x.txt", "sha256=" + "a" * 64), (True, "rule 2 fits"))
        self.assertEqual(decide("name=rapport-?.txt,max-bytes=100,sha256=" + "a" * 64), (True, "rule 1 fits"))
        for rules in (("name=rapport-*.txt,max-bytes=99",), ("name=Rapport-*.txt",), ("sha256=" + "b" * 64,),
                      ("name=rapport-*.txt,sha256=" + "b" * 64,), ("name=rapport-?.txt,max-bytes=99", "name=*.csv")):
            with self.subTest(rules=rules):
                ok, why = decide(*rules)
                self.assertFalse(ok)
                self.assertTrue(why.startswith("no rule fits"), why)


class Consent(TransferBase):
    def receive(self, rules=(), answer="ja"):
        link = Mock(partner="Kari", key="peer")
        link.settle.return_value = []
        link.wait.side_effect = [self.offer, self.packet]
        addon = Mock()
        stored = {"path": str(self.dest / self.offer["name"]), "receipt": files.control("saved", self.offer)}
        addon.call.side_effect = [self.offer, stored]
        confirm = Mock(side_effect=EOFError) if answer is EOFError else Mock(return_value=answer)
        log = Recorder()
        with redirect_stdout(io.StringIO()) as out:
            result = receive_file(link, addon, self.dest, 5, confirm=confirm, rules=list(rules), log=log)
        return SimpleNamespace(result=result, sent=[c.args[0]["kind"] for c in link.send.call_args_list],
                               confirm=confirm, log=log, out=out.getvalue())

    def test_a_rule_answers_for_the_owner_and_an_offer_no_rule_fits_is_declined(self):
        took = self.receive(accept_rules.parse_rules(["name=*.txt", "name=m*.csv,max-bytes=100"]))
        self.assertEqual((took.result, took.sent), (True, ["accept", "saved"]))
        took.confirm.assert_not_called()
        self.assertIn("Accepted: rule 2 fits", took.out)
        refused = self.receive(accept_rules.parse_rules(["name=m*.csv,max-bytes=7"]), answer="ja")
        self.assertEqual((refused.result, refused.sent), (False, ["decline"]))
        refused.confirm.assert_not_called()

    def test_without_rules_the_owner_is_asked_as_before(self):
        yes = ("y", "Y", "yes", "Yes", " YES\t", "ja", "JA", "\ufeffy", "\ufeff\ufeffJA")
        no = ("", " ", "n", "NO", "nei", "j", "yesterday", "yes please", "ja!", "yes\0", "yeſ", "\ufeff", "\ufeffn", "y\ufeff",
              " \ufeffy", None, True, EOFError)
        for answer in yes + no:
            expected = ["accept", "saved"] if answer in yes else ["decline"]
            with self.subTest(answer=answer):
                asked = self.receive(answer=answer)
                asked.confirm.assert_called_once_with("Accept and save this file? [y/N] ")
                self.assertEqual(asked.sent, expected)

    def test_the_mark_windows_powershell_puts_before_a_piped_answer_is_no_part_of_it(self):
        # 'y' | aamio-files receive ..., from Windows PowerShell 5.1 in a window that is UTF-8. Python reads the pipe in the
        # code page of the machine, where the mark is three characters.
        mark = b"\xef\xbb\xbf"
        for encoding in ("utf-8", "cp1252", "cp850"):
            for piped, taken in ((mark + b"y\r\n", True), (mark + mark + b"JA\r\n", True), (b"yes\n", True), (mark + b"n\r\n", False),
                                 (mark + b"\r\n", False), (mark + b"y", False), (mark, False), (b"y" + mark + b"\r\n", False),
                                 (b"\xff\xfey\0\r\0\n\0", False)):
                with self.subTest(encoding=encoding, piped=piped):
                    stdin = io.TextIOWrapper(io.BytesIO(piped), encoding=encoding)
                    with patch.object(sys, "stdin", stdin), redirect_stdout(io.StringIO()) as out:
                        self.assertIs(_accepts("Accept and save this file?", _ask_line), taken)
                    self.assertEqual(out.getvalue(), "Accept and save this file? [y/N] ")

    def test_a_name_another_file_has_declines_the_offer_before_the_content_is_asked_for(self):
        place, content = self.dest / self.offer["name"], self.source.read_bytes()
        rules = accept_rules.parse_rules(["name=*.csv"])
        for other in (b"x" + content[1:], content + b"x", content[:-1], b"", None):
            for given in ((), rules):
                with self.subTest(other=other, rules=bool(given)):
                    place.mkdir() if other is None else place.write_bytes(other)
                    refused = self.receive(given)
                    self.assertEqual((refused.result, refused.sent), (False, ["decline"]))
                    refused.confirm.assert_not_called()
                    self.assertEqual(refused.log.events, ["offer_received", "declined"])
                    self.assertIn("the receiving folder has another file named måling.csv, and it is not overwritten", refused.out)
                    self.assertNotIn("Accepted", refused.out)
                    if other is None:
                        place.rmdir()
                    else:
                        self.assertEqual(place.read_bytes(), other)
                        place.unlink()
        # The file itself is taken as saved, as before. One that cannot be read now is left to the check after the transfer.
        place.write_bytes(content)
        self.assertEqual(self.receive(rules).sent, ["accept", "saved"])
        with patch.object(files, "read_bytes", side_effect=PermissionError("held")):
            self.assertEqual(self.receive(rules).sent, ["accept", "saved"])
        # A rule that does not fit is the reason given, and says nothing of what the folder has.
        place.write_bytes(b"x")
        unfit = self.receive(accept_rules.parse_rules(["name=*.txt"]))
        self.assertEqual(unfit.sent, ["decline"])
        self.assertIn("Declined: no rule fits", unfit.out)
        self.assertNotIn("another file", unfit.out)

    @unittest.skipIf(os.name == "nt", "a link needs a right of its own on Windows")
    def test_a_link_with_the_name_is_in_the_way_also_when_it_leads_to_the_same_bytes_or_nowhere(self):
        place = self.dest / self.offer["name"]
        for target in (self.source, self.root / "nowhere"):
            place.symlink_to(target)
            self.assertIs(files.occupied(self.offer, self.dest), True)
            place.unlink()
        self.assertIs(files.occupied(self.offer, self.dest), False)

    def test_the_medium_is_asked_before_the_offer_and_sets_the_wait_for_the_file_on_both_sides(self):
        link = Mock(partner="Kari")
        link.wait.side_effect = [files.control("accept", self.offer), files.control("saved", self.offer)]
        addon = Mock()
        addon.call.side_effect = [self.offer, self.packet]
        with redirect_stdout(io.StringIO()):
            send_file(link, addon, self.source, 5)
        names = [call[0] for call in link.method_calls]
        self.assertLess(names.index("before_offer"), names.index("send"))
        link.phase_seconds.assert_called_once_with(5, self.offer["size"])
        self.assertIs(link.wait.call_args_list[1].args[1], link.phase_seconds.return_value)
        link = Mock(partner="Kari", key="peer")
        link.settle.return_value = []
        link.wait.side_effect = [self.offer, self.packet]
        addon = Mock()
        addon.call.side_effect = [self.offer, {"path": str(self.dest / self.offer["name"]), "receipt": files.control("saved", self.offer)}]
        link.describe.return_value = "Via: lora, about 9 s"
        with redirect_stdout(io.StringIO()) as said:
            receive_file(link, addon, self.dest, 5, rules=accept_rules.parse_rules(["name=måling.csv"]))
        link.phase_seconds.assert_called_once_with(5, self.offer["size"])
        self.assertIs(link.wait.call_args_list[1].args[1], link.phase_seconds.return_value)
        self.assertIn("Via: lora, about 9 s", said.getvalue())

    def test_the_reply_address_the_offer_named_is_shown_where_there_is_one(self):
        """The short field round of 11 December 2026: receive took a file and bound the reply address its signed offer
        named, and send --reply-to to that address was taken right after, with no aamio read between. But receive never
        showed the address, and it was read out of the home's archive of sent messages. Over HTTPS the address the
        verified offer named is said with the offer, before the line the owner is asked at. Over a transport there is
        no reply address, and nothing is said of one."""
        channel = a_channel("a" * 20)
        rt = a_runtime(self.root, channel)
        rt.client.read.return_value = (200, a_page(channel.w, count=0))
        link = Link(rt, "Kari", channel, 10)
        self.assertIsNone(link.reply_address(), "no frame has named one yet")
        link.pending.append(self.entry(self.offer))
        link.pending.append(self.entry(self.packet))
        stored = {"path": str(self.dest / self.offer["name"]), "receipt": files.control("saved", self.offer)}
        addon = Mock()
        addon.call.side_effect = [self.offer, stored]
        with redirect_stdout(io.StringIO()) as said:
            self.assertTrue(receive_file(link, addon, self.dest, 5, rules=accept_rules.parse_rules(["name=måling.csv"])))
        lines = said.getvalue().splitlines()
        self.assertEqual([line for line in lines if line.startswith("Reply address")], ["Reply address: " + "b" * 20])
        shown, sender, asked = (next(n for n, line in enumerate(lines) if line.startswith(word))
                                for word in ("Reply address:", "Sender:", "Destination:"))
        self.assertTrue(sender < shown < asked, lines)
        self.assertEqual(link.reply_address(), "b" * 20)

        # Over a transport the binding is the route both ways: no address, and no line.
        _, carried_link = Carried.link(self, FakeService())
        self.assertIsNone(carried_link.reply_address())
        over_radio = Mock(partner="Kari", key="peer")
        over_radio.settle.return_value = []
        over_radio.wait.side_effect = [self.offer, self.packet]
        over_radio.reply_address.return_value = None
        over_radio.describe.return_value = "Via: lora, at least 9 s on the medium"
        addon = Mock()
        addon.call.side_effect = [self.offer, stored]
        with redirect_stdout(io.StringIO()) as said:
            receive_file(over_radio, addon, self.dest, 5, rules=accept_rules.parse_rules(["name=måling.csv"]))
        self.assertIn("Via: lora", said.getvalue())
        self.assertNotIn("Reply address", said.getvalue())
        # And only an address is ever shown: what is no text is left out, as for the line about the medium.
        self.assertNotIn("Reply address", self.receive(accept_rules.parse_rules(["name=måling.csv"])).out)

    def test_the_events_of_a_transfer_come_in_order_and_the_sender_says_its_id(self):
        took = self.receive(accept_rules.parse_rules(["name=måling.csv"]))
        self.assertEqual(took.log.events, ["offer_received", "approved", "saved_local", "receipt_sent"])
        link = Mock(partner="Kari")
        link.wait.side_effect = [files.control("accept", self.offer), files.control("saved", self.offer)]
        addon = Mock()
        addon.call.side_effect = [self.offer, self.packet]
        log = Recorder()
        with redirect_stdout(io.StringIO()) as out:
            self.assertTrue(send_file(link, addon, self.source, 5, log=log))
        self.assertEqual(log.events, ["offer_sent", "accepted", "data_sent", "saved_receipt"])
        self.assertIn(self.offer["id"], out.getvalue())


class FakeService:
    """A transport service as the core has it: started, asked what a route takes, and what came, taken one by one.

    seconds is how long a send waits on the medium, with slack, and least the bare time its frames take there. outcomes
    says how far a mark has come each time it is asked, the last answer for good, turned what the core turned away of
    the partner's, and drained how long the core was given to let what it had queued go out."""
    def __init__(self, sealed=True, max_content=62583, seconds_per_byte=0.0, least_per_byte=0.0):
        self.started, self.asked, self.pending, self.took = 0, [], [], []
        self.route = {"via": "lora", "profile": "sealed" if sealed else "open", "sealed": sealed,
                      "max_content": max_content, "frame": 255}
        self.seconds_per_byte, self.least_per_byte = seconds_per_byte, least_per_byte
        self.outcomes, self.turned, self.drained = {}, [], []

    def start(self, background=True, offer=None):
        self.started += 1

    def limits(self, pk, size=0, wait=30):
        self.asked.append(size)
        return dict(self.route, seconds=size * self.seconds_per_byte, least=size * self.least_per_byte)

    def entries(self, skip=()):
        return [entry for entry in self.pending if entry["mark"] not in self.took]

    def taken(self, keys):
        self.took.extend(keys)

    def outcome(self, mark):
        answers = self.outcomes.get(mark) or [{"status": "unknown", "ended": None}]
        return dict(answers.pop(0) if len(answers) > 1 else answers[0])

    def refused(self, pk):
        return [dict(one) for one in self.turned]

    def drain(self, seconds=1.0):
        self.drained.append(seconds)


def carried(frame, mark, key="peer", encrypted=True, data=None):
    return {"channel": "lora", "w": None, "seq": None, "verified": True, "signed": True, "encrypted": encrypted, "replay": False,
            "from_key": key, "via": "lora", "mark": mark,
            "body": {"from": "abcd1234", "text": "aamio-files " + frame["kind"], "data": data or {"files": frame}}}


class Carried(TransferBase):
    def link(self, service=None, status="confirmed", max_seconds=600):
        rt = a_runtime(self.root, a_channel("a" * 20))
        rt.transport_service.return_value = service or FakeService()
        rt.send.return_value = {"status": status, "via": "lora", "mark": "m-1"}
        return rt, CarriedLink(rt, {"key": "peer", "name": "Kari"}, 10, max_seconds)

    def big(self):
        self.source.write_bytes(bytes(range(256)) * 64)
        return files.offer(self.source)

    def test_a_core_without_limits_is_named_before_the_transport_starts_or_anything_goes(self):
        """The field test of 9 December 2026: aamio-files 0.4.0 run from a checkout beside aamio 0.7.9 from pip stopped
        with AttributeError before the offer, and both called themselves 0.7.9. Over a transport the add-on asks the
        core's limits(), which came after 0.7.9: a core without it is named, with its version and the folder it was
        loaded from, before the transport is started or anything is sent."""
        import aamio

        class ServiceOfAnOldCore:
            """The transport service of aamio 0.7.9: started and read, and never asked what a route takes."""
            def __init__(self):
                self.started = 0

            def start(self, background=True, offer=None):
                self.started += 1

            def entries(self, skip=()):
                return []

            def taken(self, keys):
                pass

        class ServiceOfTheFirstFieldPackage(ServiceOfAnOldCore):
            """The transport service of 0.7.10.dev2, the packages of the field round of 10 December: it says what a
            route takes, and not how far a mark has come or what it turned away."""
            def limits(self, pk, size=0, wait=30):
                return {"via": "lora", "profile": "sealed", "sealed": True, "max_content": 62583, "frame": 255, "seconds": 0.0}

        for service in (ServiceOfAnOldCore(), ServiceOfTheFirstFieldPackage()):
            with self.subTest(service=type(service).__name__):
                rt = a_runtime(self.root, a_channel("a" * 20))
                rt.transport_service.return_value = service
                with self.assertRaises(TransferError) as stopped:
                    CarriedLink(rt, {"key": "peer", "name": "Kari"}, 10, 600)
                said = str(stopped.exception)
                self.assertIn("aamio 0.7.16 or later", said)
                self.assertIn("--no-index", said)
                self.assertIn("The aamio loaded here is %s, from" % aamio.__version__, said)
                self.assertIn(os.path.dirname(os.path.abspath(aamio.__file__)), said)
                self.assertIn("Nothing was sent or received.", said)
                self.assertEqual(service.started, 0)
                rt.send.assert_not_called()

    def test_the_transport_is_started_and_a_frame_goes_to_the_partner_as_a_message_over_it(self):
        service = FakeService()
        rt, link = self.link(service)
        self.assertEqual(service.started, 1)
        link.send(self.offer)
        rt.send.assert_called_once_with("peer", "aamio-files offer", {"files": self.offer})
        self.assertIn("lora", link.describe(self.offer))

    def test_only_the_partner_s_sealed_frames_of_this_transfer_are_taken_and_the_rest_is_left_for_read(self):
        service = FakeService()
        rt, link = self.link(service)
        accept = files.control("accept", self.offer)
        service.pending = [carried(accept, "chat", data={"note": "a message, no frame"}),
                           carried(accept, "stranger", key="other"),
                           carried(accept, "readable", encrypted=False),
                           carried(dict(accept, id="1" * 32), "another-transfer"),
                           carried(accept, "this-one")]
        with self.clocked():
            self.assertEqual(link.wait(("accept", "decline"), 10, self.offer), accept)
        self.assertEqual(service.took, ["this-one"])
        self.assertEqual([entry["mark"] for entry in service.entries()], ["chat", "stranger", "readable", "another-transfer"])

    def test_a_wait_with_nothing_for_it_ends_in_a_timeout(self):
        rt, link = self.link()
        with self.clocked(), self.assertRaisesRegex(TransferError, "Timed out"):
            link.wait(("accept",), 10, self.offer)

    def test_a_file_too_large_for_one_message_on_the_medium_stops_before_the_offer(self):
        offer = self.big()
        service = FakeService(max_content=13878)
        rt, link = self.link(service)
        most = 3 * ((13878 - carried_size(0)) // 4)
        with redirect_stdout(io.StringIO()), self.assertRaises(Refused) as stopped:
            link.before_offer(offer)
        self.assertIn("lora", str(stopped.exception))
        self.assertIn(str(most), str(stopped.exception))
        self.assertLessEqual(carried_size(most), 13878)
        self.assertGreater(carried_size(most + 3), 13878)
        rt.send.assert_not_called()

    def test_a_readable_route_takes_no_file(self):
        rt, link = self.link(FakeService(sealed=False))
        with redirect_stdout(io.StringIO()), self.assertRaisesRegex(Refused, "only sent sealed"):
            link.before_offer(self.offer)

    def test_a_transfer_slower_than_the_owner_allows_stops_before_the_offer(self):
        offer = self.big()
        service = FakeService(least_per_byte=0.05)
        expected = 0.05 * (carried_size(offer["size"]) + 3 * SMALL_LEAST)
        rt, link = self.link(service, max_seconds=600)
        with redirect_stdout(io.StringIO()), self.assertRaises(Refused) as stopped:
            link.before_offer(offer)
        self.assertIn("--max-seconds", str(stopped.exception))
        self.assertIn("at least %d s" % int(expected), str(stopped.exception))
        rt, link = self.link(FakeService(least_per_byte=0.05), max_seconds=math.ceil(expected))
        with redirect_stdout(io.StringIO()) as said:
            link.before_offer(offer)
        self.assertIn("at least %d s" % int(expected), said.getvalue())
        # The limit is held against the time the frames take, and not against how long a send waits for them: over LoRa
        # in the field round of 10 December 2026 a file of 8 KiB was stopped at 612 s of waiting, and took a third of it.
        rt, link = self.link(FakeService(seconds_per_byte=1.0, least_per_byte=0.01), max_seconds=600)
        with redirect_stdout(io.StringIO()):
            link.before_offer(offer)
        # Frames that take exactly what the owner allows go, and a second more than that does not.
        exactly = carried_size(offer["size"]) + 3 * SMALL_LEAST
        rt, link = self.link(FakeService(least_per_byte=1.0), max_seconds=exactly)
        with redirect_stdout(io.StringIO()):
            link.before_offer(offer)
        rt, link = self.link(FakeService(least_per_byte=1.0), max_seconds=exactly - 1)
        with redirect_stdout(io.StringIO()), self.assertRaises(Refused):
            link.before_offer(offer)

    def test_the_wait_for_the_file_and_its_receipt_is_as_long_as_the_medium_needs(self):
        service = FakeService(seconds_per_byte=0.01)
        rt, link = self.link(service)
        self.assertEqual(link.phase_seconds(10, 16384), math.ceil(3 * 0.01 * carried_size(16384)))
        self.assertEqual(link.phase_seconds(1000, 16384), 1000)
        channel = a_channel("a" * 20)
        self.assertEqual(Link(a_runtime(self.root, channel), "Kari", channel, 10).phase_seconds(10, 16384), 10)

    def test_a_frame_whose_delivery_is_unknown_is_said(self):
        rt, link = self.link(status="unknown")
        with self.assertRaisesRegex(TransferError, "lora"):
            link.send(self.offer)
        for status in ("confirmed", "handed_over", "queued"):
            with self.subTest(status=status):
                rt, link = self.link(status=status)
                link.send(self.offer)

    def test_the_size_counted_is_the_body_the_core_sends(self):
        packet = files.pack(self.source, self.offer)
        body = {"from": "0" * 8, "text": "aamio-files data", "data": {"files": packet}, "seen": "0" * 64}
        self.assertEqual(carried_size(self.offer["size"]),
                         len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")))


class CarriedCommand(CommandBase):
    def bound(self):
        rt = a_runtime(self.root, a_channel("a" * 20))
        rt._bound_partner.return_value = {"key": "peer", "name": "Kari"}
        rt.transport_service.return_value = FakeService()
        return rt

    def test_a_partner_bound_to_a_transport_is_reached_over_it_and_never_over_https(self):
        for words in (("receive", "Kari", str(self.dest)), ("send", "Kari", str(self.source))):
            with self.subTest(mode=words[0]):
                rt = self.bound()
                done = self.cli(*words, runtime=rt)
                self.assertEqual(done.code, 0, done.err)
                called = done.received if words[0] == "receive" else done.sent
                self.assertIsInstance(called.call_args.args[0], CarriedLink)
                rt.ensure_inbox.assert_not_called()
                rt.publish_presence.assert_not_called()

    def test_https_words_for_a_partner_on_a_transport_stop_before_anything_is_sent(self):
        for words in (("--channel", "poke-1", "receive", "Kari", "."),
                      ("receive", "Kari", ".", "--open-channel"),
                      ("send", "Kari", str(self.source), "--reply-to", "b" * 20)):
            with self.subTest(words=words):
                rt = self.bound()
                done = self.cli(*words, runtime=rt)
                self.assertEqual(done.code, 2, done.err)
                self.assertIn("transport", done.err)
                rt.send.assert_not_called()
                rt.open_channel_with.assert_not_called()

    def test_max_seconds_is_a_whole_number_of_seconds(self):
        for value in ("0", "-5", "ti"):
            with self.subTest(value=value):
                self.assertEqual(self.cli("send", "Kari", str(self.source), "--max-seconds", value).code, ("usage", 2))

    def test_a_refusal_before_sending_exits_with_2(self):
        with patch("aamio_files.transfer.run", side_effect=Refused("Too large for lora.")), \
                redirect_stderr(io.StringIO()) as said:
            self.assertEqual(main(), 2)
        self.assertIn("Too large for lora.", said.getvalue())


class FieldTest(CommandBase):
    """What the field test of 9 December found, held."""

    def test_the_host_runs_where_the_core_runs_the_add_on_enabled_or_named_in_aamio_addons(self):
        self.assertEqual(self.cli("receive", "Kari", str(self.dest)).code, 0)
        done = self.cli("receive", "Kari", str(self.dest), running=("domain",))
        self.assertEqual(done.code, ("usage", 2))
        self.assertIn("aamio addon enable files", done.err)
        done.made.assert_not_called()

    def test_a_refusal_of_the_add_on_is_said_in_its_own_words(self):
        """The words an agent gets over MCP and the ones on the terminal are the same, so one text can be looked up for
        both. A refusal without a fix is said with its error, and one without either as a refusal."""
        from aamio_files.transfer import Addon
        for answer, said in (({"reason": "file_limit", "fix": "Select a regular file of at most 16384 bytes."}, "Select a regular file of at most 16384 bytes."),
                             ({"reason": "invalid_name", "fix": "Use a short filename with letters."}, "Use a short filename with letters."),
                             ({"reason": "content_changed", "fix": "The contents do not match."}, "The contents do not match."),
                             ({"reason": "name_in_use", "fix": "Check the destination file."}, "Check the destination file."),
                             ({"reason": "something_new", "fix": "A fix the host does not know."}, "A fix the host does not know."),
                             ({"error": "The add-on did not start."}, "The add-on did not start."),
                             ({}, "The add-on refused the call.")):
            with self.subTest(answer=answer):
                given = subprocess_result(2, json.dumps(answer))
                with patch("aamio_files.transfer.subprocess.run", return_value=given), self.assertRaises(TransferError) as refused:
                    Addon(self.root).call("offer", self.source)
                self.assertEqual(str(refused.exception), said)

    def test_a_file_the_add_on_will_not_offer_stops_the_send_with_code_2(self):
        """A file over the add-on's own limit ended a send with 1, the code an unclear delivery has, while one too large
        for the medium ended it with 2: nothing was sent either time, and a script could not tell the two apart (the
        field round of 10 December 2026). What the add-on refuses of the file chosen, before any offer, is a refusal
        before sending. The same answer to pack comes after the offer was accepted, and is none."""
        from aamio_files.transfer import Addon
        answer = lambda reason: subprocess_result(2, json.dumps({"reason": reason, "fix": "A fix."}))
        for reason in ("file_limit", "invalid_name"):
            with self.subTest(reason=reason):
                with patch("aamio_files.transfer.subprocess.run", return_value=answer(reason)), self.assertRaises(Refused) as stopped:
                    Addon(self.root).call("offer", self.source)
                self.assertEqual(str(stopped.exception), "A fix.")
        for command, reason in (("pack", "file_limit"), ("pack", "invalid_name"), ("offer", "content_changed"),
                                ("offer", "something_new"), ("store", "name_in_use")):
            with self.subTest(command=command, reason=reason):
                with patch("aamio_files.transfer.subprocess.run", return_value=answer(reason)), self.assertRaises(TransferError) as failed:
                    Addon(self.root).call(command, self.source)
                self.assertNotIsInstance(failed.exception, Refused)
        with patch("aamio_files.transfer.subprocess.run", return_value=answer("file_limit")), \
                patch("aamio_files.transfer.run", side_effect=lambda: Addon(self.root).call("offer", self.source)), \
                redirect_stderr(io.StringIO()) as said:
            self.assertEqual(main(), 2)
        self.assertEqual(said.getvalue().strip(), "A fix.")

    def test_an_offer_that_came_before_the_receiver_started_is_passed_over_and_said(self):
        old = dict(self.offer, id="1" * 32)
        channel = a_channel("a" * 20)
        rt = a_runtime(self.root, channel)
        raw = lambda seq: {"seq": seq, "from": "peer", "verified": True}
        pages = [(200, a_page(channel.w, raw(1), count=1)),
                 (200, a_page(channel.w, raw(1), raw(2), count=2))]
        rt.client.read.side_effect = lambda w, key, after, wait, limit: pages[0] if len(pages) == 1 else pages.pop(0)
        rt._read_entry.side_effect = lambda channel, raw: dict(self.entry(old if raw["seq"] == 1 else self.offer), seq=raw["seq"])
        link = Link(rt, "Kari", channel, 10)
        with self.clocked(), redirect_stdout(io.StringIO()) as said:
            link.start_fresh()
            self.assertEqual(link.wait(("offer",), 10), self.offer)
        self.assertIn(old["id"], said.getvalue())
        service = FakeService()
        rt, carried_link = Carried.link(self, service)
        service.pending = [carried(old, "stale")]
        with redirect_stdout(io.StringIO()) as said:
            carried_link.start_fresh()
            service.pending.append(carried(self.offer, "new"))
            with self.clocked():
                self.assertEqual(carried_link.wait(("offer",), 10), self.offer)
        self.assertEqual(service.took, ["new"])
        self.assertIn(old["id"], said.getvalue())

    def test_the_receiver_starts_fresh_before_it_waits_for_an_offer(self):
        link = Mock(partner="Kari", key="peer")
        link.settle.return_value = []
        link.wait.side_effect = [self.offer, self.packet]
        addon = Mock()
        addon.call.side_effect = [self.offer, {"path": str(self.dest / self.offer["name"]), "receipt": files.control("saved", self.offer)}]
        with redirect_stdout(io.StringIO()):
            receive_file(link, addon, self.dest, 5, rules=accept_rules.parse_rules(["name=måling.csv"]))
        names = [call[0] for call in link.method_calls]
        self.assertLess(names.index("start_fresh"), names.index("wait"))

    def test_the_estimate_is_said_as_the_least_time_the_medium_needs(self):
        rt, link = Carried.link(self, FakeService(least_per_byte=0.01))
        with redirect_stdout(io.StringIO()) as said:
            link.before_offer(self.offer)
        self.assertIn("at least", said.getvalue())


class ArrivingService(FakeService):
    """What came is there from the second look on: the first look is the receiver's own, before it waits for an offer."""
    def __init__(self, *arguments, **named):
        super().__init__(*arguments, **named)
        self.looks = 0

    def entries(self, skip=()):
        self.looks += 1
        return [] if self.looks == 1 else super().entries(skip)


class FieldRound(TransferBase):
    """What the field round of 10 December 2026 found, over LoRa between a PC and a CardputerZero, held."""

    def link(self, service, sends):
        rt = a_runtime(self.root, a_channel("a" * 20))
        rt.transport_service.return_value = service
        rt.send.side_effect = [dict({"via": "lora"}, **one) for one in sends]
        return rt, CarriedLink(rt, {"key": "peer", "name": "Kari"}, 10, 600)

    def timed(self):
        clock = Clock()
        return clock, patch.multiple("aamio_files.transfer.time", monotonic=clock.monotonic, sleep=clock.sleep)

    def receiving(self, outcomes):
        """A receive of the one file with a rule that takes it: the accept gets its receipt, and the saved the outcomes."""
        service = ArrivingService(seconds_per_byte=0.05)
        service.pending = [carried(self.offer, "offer-in"), carried(self.packet, "data-in")]
        service.outcomes["m-saved"] = outcomes
        rt, link = self.link(service, [{"status": "confirmed", "mark": "m-accept"}, {"status": "handed_over", "mark": "m-saved"}])
        addon = Mock()
        addon.call.side_effect = [self.offer, {"path": str(self.dest / self.offer["name"]), "receipt": files.control("saved", self.offer)}]
        return service, rt, link, addon

    def test_the_time_said_is_the_time_the_frames_take_on_the_medium_and_not_how_long_a_send_waits(self):
        """Finding 14. After the test of 9 December the estimate was called the least a transfer takes, and it was the
        core's wait for a send, with slack: over LoRa 1 KiB took 69 s against "at least 280 s" and 16 KiB 431 s against
        "at least 986 s", and 8 KiB was stopped by the limit of 600 s. What is said, and held against the limit, is the
        time the frames take on the medium; the wait for the file is still the core's."""
        size = self.offer["size"]
        least = 0.01 * (carried_size(size) + 3 * SMALL_LEAST)
        waited = 0.05 * (carried_size(size) + 3 * SMALL_CONTENT)
        rt, link = self.link(FakeService(seconds_per_byte=0.05, least_per_byte=0.01), [])
        with redirect_stdout(io.StringIO()) as said:
            link.before_offer(self.offer)
        self.assertIn("at least %d s" % int(least), said.getvalue())
        self.assertNotIn(str(round(waited)), said.getvalue())
        self.assertIn("at least %d s" % int(least), link.describe(self.offer))
        self.assertEqual(link.phase_seconds(1, size), math.ceil(3 * 0.05 * carried_size(size)))
        # A medium the frames take no time on is not said to take at least 0 s.
        rt, fast = self.link(FakeService(), [])
        with redirect_stdout(io.StringIO()) as said:
            fast.before_offer(self.offer)
        self.assertIn("less than one second", said.getvalue())
        self.assertNotIn("at least", said.getvalue())
        self.assertIn("less than one second", fast.describe(self.offer))

    def test_at_least_is_whole_seconds_and_never_more_than_the_frames_take(self):
        """The number after "at least" is one the frames have used for certain: 49.5 seconds is at least 49, and rounded
        it was said as at least 50, which a transfer on a medium that loses nothing would have beaten."""
        for seconds, said in ((0, "less than one second"), (0.99, "less than one second"), (1, "at least 1 s"), (1.99, "at least 1 s"),
                              (49.5, "at least 49 s"), (403.9, "at least 403 s")):
            self.assertEqual(spoken(seconds), said)

    def test_the_receiver_waits_until_the_sender_has_the_word_that_the_file_is_saved(self):
        """Finding 12. The receiver wrote that the file was saved, waited as long as one send does and left with 0; the
        message lay in the outbox, where nothing sent it again, and the sender waited. It stays until the receipt for
        it has come, the core sending it again meanwhile, and says that it came."""
        service, rt, link, addon = self.receiving([{"status": "handed_over", "ended": None}, {"status": "queued", "ended": None},
                                                   {"status": "confirmed", "ended": None}])
        clock, timed = self.timed()
        with timed, redirect_stdout(io.StringIO()) as said:
            self.assertIs(receive_file(link, addon, self.dest, 5, rules=accept_rules.parse_rules(["name=måling.csv"])), True)
        self.assertEqual([call.args[1] for call in rt.send.call_args_list], ["aamio-files accept", "aamio-files saved"])
        self.assertIn("Saved and checked", said.getvalue())
        self.assertIn("Kari has acknowledged that the file is saved.", said.getvalue())
        self.assertGreaterEqual(clock.now, 2.0, "it looked at least twice before the receipt was there")
        self.assertEqual(len(service.drained), 1)

    def test_a_receipt_that_never_comes_is_said_with_what_sends_the_message_again_and_the_code_is_4(self):
        service, rt, link, addon = self.receiving([{"status": "handed_over", "ended": None}])
        log = Recorder()
        clock, timed = self.timed()
        with timed, redirect_stdout(io.StringIO()), self.assertRaises(Unconfirmed) as left:
            receive_file(link, addon, self.dest, 5, rules=accept_rules.parse_rules(["name=måling.csv"]), log=log)
        said = str(left.exception)
        for part in ("saved", "Kari", "aamio read --wait", "outbox"):
            self.assertIn(part, said)
        # What goes again is taken only while the sender's command still waits: once it has ended, its aamio turns the
        # word away, the session it went in being over there, and the core here gives it up. Run end to end in the
        # release check of 11 December 2026, the message promised the word and the sender never got it.
        for part in ("only while the command at Kari is still waiting", "in another way"):
            self.assertIn(part, said)
        self.assertNotIn("until then", said.lower())
        # As long as three sends of a small message wait on this medium, and at least the timeout asked for.
        self.assertEqual(link.answer_seconds(5), math.ceil(3 * 0.05 * SMALL_CONTENT))
        self.assertEqual(link.answer_seconds(1000), 1000)
        self.assertGreaterEqual(clock.now, link.answer_seconds(5))
        self.assertEqual(log.events[-2:], ["receipt_sent", "receipt_unconfirmed"])
        with patch("aamio_files.transfer.run", side_effect=Unconfirmed(said)), redirect_stderr(io.StringIO()) as shown:
            self.assertEqual(main(), 4)
        self.assertIn("aamio read --wait", shown.getvalue())

    def test_whatever_stops_the_word_after_the_file_is_saved_leaves_the_same_state_and_the_code_is_4(self):
        """The file is saved and checked, and the sender has not got the word: that is one state whatever stopped the
        word, and a program that reads the exit code has to know the file is there. Tries used without a receipt, and a
        send the partner's aamio never answered, ended with code 1 and no word that the file was saved."""
        rules = accept_rules.parse_rules(["name=måling.csv"])
        service, rt, link, addon = self.receiving([{"status": "handed_over", "ended": None}, {"status": "unknown", "ended": None}])
        log = Recorder()
        clock, timed = self.timed()
        with timed, redirect_stdout(io.StringIO()), self.assertRaises(Unconfirmed) as left:
            receive_file(link, addon, self.dest, 5, rules=rules, log=log)
        for part in ("The file is saved and checked here", "Kari", "all the tries are used"):
            self.assertIn(part, str(left.exception))
        self.assertNotIn("is sent again the next time", str(left.exception), "its tries are used: nothing sends it again")
        self.assertEqual(log.events[-2:], ["receipt_sent", "receipt_unconfirmed"])
        # The send of the word itself got no session: nothing was sent, and nothing lies in the outbox.
        service, rt, link, addon = self.receiving([])
        rt.send.side_effect = [{"via": "lora", "status": "confirmed", "mark": "m-accept"},
                               RuntimeError("the partner did not answer on lora within 60 seconds, so nothing was sent.")]
        log = Recorder()
        clock, timed = self.timed()
        with timed, redirect_stdout(io.StringIO()), self.assertRaises(Unconfirmed) as left:
            receive_file(link, addon, self.dest, 5, rules=rules, log=log)
        for part in ("The file is saved and checked here", "Kari", "nothing was sent"):
            self.assertIn(part, str(left.exception))
        self.assertEqual(log.events[-2:], ["saved_local", "receipt_unconfirmed"])
        # Over HTTPS nothing is changed: what stops the word there is the error it was.
        https = Mock(partner="Kari", key="peer")
        https.wait.side_effect = [self.offer, self.packet]
        https.send.side_effect = [None, TransferError("The service did not answer.")]
        addon = Mock()
        addon.call.side_effect = [self.offer, {"path": str(self.dest / self.offer["name"]), "receipt": files.control("saved", self.offer)}]
        with redirect_stdout(io.StringIO()), self.assertRaises(TransferError) as stopped:
            receive_file(https, addon, self.dest, 5, rules=rules)
        self.assertNotIsInstance(stopped.exception, Unconfirmed)
        self.assertEqual(str(stopped.exception), "The service did not answer.")

    def test_what_stops_the_last_wait_ends_nothing_that_was_decided_before_it(self):
        """The last wait is for the core's own receipts, after the transfer is decided. A transport that went down then,
        or a frame of this side's whose tries ran out, is said and changes nothing: a file the receiver has confirmed is
        received, and a save that failed is the error it was."""
        class Down(ArrivingService):
            def limits(self, pk, size=0, wait=30):
                if self.down:
                    raise RuntimeError("lora did not come up within 30 seconds, so what it carries is not known")
                return super().limits(pk, size, wait)

            def taken(self, keys):
                super().taken(keys)
                # The transport goes down as the receiver's last word is taken.
                self.down = "saved-in" in self.took

        service = Down(seconds_per_byte=0.05)
        service.down = False
        service.pending = [carried(files.control("accept", self.offer), "accept-in"), carried(files.control("saved", self.offer), "saved-in")]
        rt, link = self.link(service, [{"status": "confirmed", "mark": "m-offer"}, {"status": "confirmed", "mark": "m-data"}])
        addon = Mock()
        addon.call.side_effect = [self.offer, self.packet]
        clock, timed = self.timed()
        with timed, redirect_stdout(io.StringIO()) as said, redirect_stderr(io.StringIO()) as trouble:
            self.assertIs(send_file(link, addon, self.source, 5), True)
        self.assertIn("Received by Kari", said.getvalue())
        self.assertIn("did not come up", trouble.getvalue())
        # A save that failed here stays the error it was, though the word about it ran out of tries.
        service = ArrivingService(seconds_per_byte=0.05)
        service.pending = [carried(self.offer, "offer-in"), carried(self.packet, "data-in")]
        service.outcomes["m-failed"] = [{"status": "unknown", "ended": None}]
        rt, link = self.link(service, [{"status": "confirmed", "mark": "m-accept"}, {"status": "handed_over", "mark": "m-failed"}])
        addon = Mock()
        addon.call.side_effect = [self.offer, OSError("the disk is full")]
        clock, timed = self.timed()
        with timed, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as trouble, self.assertRaisesRegex(OSError, "the disk is full"):
            receive_file(link, addon, self.dest, 5, rules=accept_rules.parse_rules(["name=måling.csv"]))
        self.assertIn("all the tries are used", trouble.getvalue())
        self.assertNotIn("outbox", trouble.getvalue(), "nothing sends it again, so nothing says that it waits there")
        # And a decline whose tries ran out is a decline all the same, with what became of it said.
        service = ArrivingService(seconds_per_byte=0.05)
        service.pending = [carried(self.offer, "offer-in")]
        service.outcomes["m-decline"] = [{"status": "unknown", "ended": None}]
        rt, link = self.link(service, [{"status": "queued", "mark": "m-decline"}])
        addon = Mock()
        addon.call.side_effect = [self.offer]
        clock, timed = self.timed()
        with timed, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as trouble:
            self.assertIs(receive_file(link, addon, self.dest, 5, rules=accept_rules.parse_rules(["name=noe-annet.txt"])), False)
        self.assertIn("all the tries are used", trouble.getvalue())
        self.assertNotIn("outbox", trouble.getvalue())

    def test_a_decline_that_gets_no_receipt_is_said_too(self):
        service = ArrivingService(seconds_per_byte=0.05)
        service.pending = [carried(self.offer, "offer-in")]
        service.outcomes["m-decline"] = [{"status": "queued", "ended": None}]
        rt, link = self.link(service, [{"status": "queued", "mark": "m-decline"}])
        addon = Mock()
        addon.call.side_effect = [self.offer]
        clock, timed = self.timed()
        with timed, redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as said:
            self.assertIs(receive_file(link, addon, self.dest, 5, rules=accept_rules.parse_rules(["name=noe-annet.txt"])), False)
        self.assertIn("has not acknowledged the decline", said.getvalue())
        self.assertIn("Kari", said.getvalue())
        self.assertIn("only while the command at Kari is still waiting", said.getvalue())

    def test_the_sender_lets_the_receipt_for_the_last_message_go_out_and_waits_for_none_of_its_own(self):
        """The sender leaves when the word that the file is saved has come. The receipt the core owes for that word is
        queued then, and has to go out before the transport stops, or the receiver waits for it; the sender's own
        offer and data need no receipt any more, so it waits for none."""
        service = ArrivingService(seconds_per_byte=0.05)
        service.pending = [carried(files.control("accept", self.offer), "accept-in"), carried(files.control("saved", self.offer), "saved-in")]
        # The offer's tries run out after the accept has come: the answer showed that it arrived, so that ends nothing.
        service.outcomes["m-offer"] = [{"status": "handed_over", "ended": None}, {"status": "handed_over", "ended": None},
                                       {"status": "unknown", "ended": None}]
        service.outcomes["m-data"] = [{"status": "handed_over", "ended": None}]
        rt, link = self.link(service, [{"status": "handed_over", "mark": "m-offer"}, {"status": "handed_over", "mark": "m-data"}])
        addon = Mock()
        addon.call.side_effect = [self.offer, self.packet]
        clock, timed = self.timed()
        with timed, redirect_stdout(io.StringIO()) as said:
            self.assertIs(send_file(link, addon, self.source, 5), True)
        self.assertIn("Received by Kari", said.getvalue())
        self.assertLess(clock.now, 10, "no wait for the receipts of the offer and the data")
        self.assertEqual(len(service.drained), 1)
        self.assertGreaterEqual(service.drained[0], 1.0)

    def test_a_frame_the_partner_s_aamio_did_not_store_goes_again_in_a_new_session_and_only_once(self):
        """Findings 10 and 15. A message that comes in a session past its lifetime, or one opened before the partner's
        aamio started again, is not stored there and never will be, and a receipt of kind 3 or 4 says so. Neither side
        said anything, and the sender waited to its timeout. The frame goes again, which the core does in a new
        session, and the terminal says it."""
        rt, link = self.link(FakeService(), [{"status": "unknown", "ended": "not_stored", "mark": "m-1"}, {"status": "confirmed", "mark": "m-2"}])
        with redirect_stderr(io.StringIO()) as said:
            link.send(self.offer)
        self.assertEqual(rt.send.call_count, 2)
        self.assertEqual(rt.send.call_args_list[0], rt.send.call_args_list[1])
        self.assertIn("in a new session", said.getvalue())
        self.assertIn("Kari", said.getvalue())
        self.assertIn("had ended there", said.getvalue())
        self.assertNotIn("may or may not have it", said.getvalue())
        # A session the partner's aamio does not know any more is another matter: the frame may have come there before
        # the session was lost, and the terminal says that rather than that it was not taken.
        for ended in ("session_unknown", "session_unknown_other"):
            rt, link = self.link(FakeService(), [{"status": "unknown", "ended": ended, "mark": "m-1"}, {"status": "confirmed", "mark": "m-2"}])
            with redirect_stderr(io.StringIO()) as said:
                link.send(self.offer)
            self.assertEqual(rt.send.call_count, 2, ended)
            self.assertIn("does not know the session", said.getvalue())
            self.assertIn("may or may not have it", said.getvalue())
            self.assertIn("in a new session", said.getvalue())
            self.assertNotIn("had ended", said.getvalue())
        rt, link = self.link(FakeService(), [{"status": "unknown", "ended": "session_unknown", "mark": "m-1"},
                                             {"status": "unknown", "ended": "not_stored", "mark": "m-2"}])
        with redirect_stderr(io.StringIO()), self.assertRaisesRegex(TransferError, "in a new session either"):
            link.send(self.offer)
        self.assertEqual(rt.send.call_count, 2)
        # Another frame of the same transfer has its own one time.
        rt, link = self.link(FakeService(), [{"status": "unknown", "ended": "not_stored", "mark": "m-1"}, {"status": "confirmed", "mark": "m-2"},
                                             {"status": "unknown", "ended": "not_stored", "mark": "m-3"}, {"status": "confirmed", "mark": "m-4"}])
        with redirect_stderr(io.StringIO()):
            link.send(self.offer)
            link.send(self.packet)
        self.assertEqual(rt.send.call_count, 4)
        # An unknown outcome that no receipt of kind 3 or 4 explains is no reason to send again: it may have arrived.
        rt, link = self.link(FakeService(), [{"status": "unknown", "ended": None, "mark": "m-1"}])
        with self.assertRaisesRegex(TransferError, "got no receipt for offer"):
            link.send(self.offer)
        self.assertEqual(rt.send.call_count, 1)

    def test_a_frame_refused_while_its_answer_is_waited_for_goes_again_and_one_out_of_tries_ends_the_wait(self):
        service = FakeService()
        service.outcomes["m-1"] = [{"status": "handed_over", "ended": None}, {"status": "unknown", "ended": "not_stored"}]
        service.outcomes["m-2"] = [{"status": "confirmed", "ended": None}]
        rt, link = self.link(service, [{"status": "handed_over", "mark": "m-1"}, {"status": "handed_over", "mark": "m-2"}])
        link.send(self.offer)
        with self.clocked(), redirect_stderr(io.StringIO()) as said, self.assertRaisesRegex(TransferError, "Timed out"):
            link.wait(("accept", "decline"), 10, self.offer)
        self.assertEqual(rt.send.call_count, 2, "the offer went again while the accept was waited for")
        self.assertIn("in a new session", said.getvalue())
        service = FakeService()
        service.outcomes["m-1"] = [{"status": "unknown", "ended": None}]
        rt, link = self.link(service, [{"status": "queued", "mark": "m-1"}])
        link.send(self.offer)
        with self.clocked(), self.assertRaisesRegex(TransferError, "No receipt for offer"):
            link.wait(("accept", "decline"), 10, self.offer)
        self.assertEqual(rt.send.call_count, 1)

    def test_a_message_of_the_partner_s_that_the_core_turned_away_is_said_once_and_what_cost_no_message_is_not(self):
        service = FakeService()
        service.turned = [{"session": "ab" * 8, "code": "carry_session_expired"}, {"session": "cd" * 8, "code": "carry_nonce_used"}]
        rt, link = self.link(service, [])
        with self.clocked(), redirect_stderr(io.StringIO()) as said, self.assertRaisesRegex(TransferError, "Timed out"):
            link.wait(("offer",), 10)
        self.assertEqual(said.getvalue().count("turned away"), 1)
        self.assertIn("Kari", said.getvalue())
        self.assertIn("had ended here", said.getvalue())
        self.assertNotIn("carry_nonce_used", said.getvalue())
        # No receipt went back for it, as the core says, so the partner's aamio sends it again to no end: said as it is.
        self.assertIn("Kari's aamio is not told", said.getvalue())
        service = FakeService()
        service.turned = [{"session": "ab" * 8, "code": "carry_session_expired", "answered": True},
                          {"session": "ef" * 8, "code": "carry_too_large", "answered": False}]
        rt, link = self.link(service, [])
        with self.clocked(), redirect_stderr(io.StringIO()) as said, self.assertRaisesRegex(TransferError, "Timed out"):
            link.wait(("offer",), 10)
        lines = said.getvalue().splitlines()
        self.assertEqual(len(lines), 2, lines)
        self.assertIn("had ended here", lines[0])
        self.assertIn("Kari's aamio is told.", lines[0])
        self.assertIn("larger than the partner's profile", lines[1])
        self.assertIn("Kari's aamio is not told", lines[1])

    def test_over_https_there_is_no_receipt_to_wait_for(self):
        channel = a_channel("a" * 20)
        https = Link(a_runtime(self.root, channel), "Kari", channel, 10)
        self.assertEqual(https.settle(("saved",), 60), [])
        self.assertEqual(https.answer_seconds(7), 7)


def subprocess_result(code, stdout):
    return SimpleNamespace(returncode=code, stdout=stdout, stderr="")


class Log(TransferBase):
    def test_a_line_per_event_with_the_transfer_and_never_a_key_or_what_the_file_holds(self):
        path = self.root / "logg.jsonl"
        log = TransferLog(path, "receive", "Kari", "K" * 43)
        with patch("aamio_files.translog.os.fsync", wraps=os.fsync) as synced:
            log.event("offer_received", dict(self.offer, base64="SEMMELIG"))
            log.event("error", error="TransferError", detail="tidsavbrudd")
        self.assertEqual(synced.call_count, 2, "every line reaches the disk before the transfer goes on")
        text = path.read_text(encoding="utf-8")
        rows = [json.loads(line) for line in text.splitlines()]
        self.assertEqual([row["event"] for row in rows], ["offer_received", "error"])
        for row in rows:
            self.assertEqual({k: row[k] for k in ("id", "name", "size", "sha256")},
                             {k: self.offer[k] for k in ("id", "name", "size", "sha256")})
            self.assertEqual((row["partner"], row["key8"], row["mode"]), ("Kari", "K" * 8, "receive"))
        self.assertEqual(rows[1]["detail"], "tidsavbrudd")
        self.assertNotIn("K" * 9, text)
        self.assertNotIn("SEMMELIG", text)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertIsNone(TransferLog(None, "send", "Kari", "K" * 43).event("start"))

    def refusing(self, which):
        """os.open, refusing the log's own calls numbered in which, counted from 1. Only a call that appends is the
        log's: on Linux the clean-up of a temporary folder opens folders through os.open too, and counted with the
        log's lines it took the refusal meant for one of them (the Linux round of the release check, 11 December 2026)."""
        calls, real = [], os.open

        def opened(*args, **kwargs):
            if len(args) > 1 and args[1] & os.O_APPEND:
                calls.append(args)
                if len(calls) in which:
                    raise PermissionError(13, "Permission denied", str(args[0]))
            return real(*args, **kwargs)
        return patch("aamio_files.translog.os.open", side_effect=opened)

    def test_the_first_line_has_to_be_written_and_a_later_one_that_cannot_be_is_said(self):
        """The release check of 11 December 2026, point 2: a line the log could not take went out of the command as an
        error, whatever the transfer had done by then. The first line shows that the log can be kept at all, and a
        transfer whose owner asked for a log does not begin without one, as before. A later line that cannot be written
        is said, and the transfer goes on: the next line is tried as any other."""
        nowhere = TransferLog(self.root / "finnes-ikke" / "logg.jsonl", "send", "Kari", "K" * 43)
        said = io.StringIO()
        with redirect_stderr(said), self.assertRaises(OSError):
            nowhere.event("start")
        self.assertEqual(said.getvalue(), "")
        path = self.root / "logg.jsonl"
        log = TransferLog(path, "receive", "Kari", "K" * 43)
        with redirect_stderr(said), self.refusing({2}):
            self.assertEqual(log.event("start")["event"], "start")
            self.assertIsNone(log.event("saved_local", self.offer, path="x"))
            self.assertEqual(log.event("receipt_sent")["event"], "receipt_sent")
        self.assertEqual([json.loads(line)["event"] for line in path.read_text(encoding="utf-8").splitlines()],
                         ["start", "receipt_sent"])
        self.assertEqual(len(said.getvalue().splitlines()), 1)
        for word in ("saved_local", str(path), "Permission denied", "The transfer continues"):
            self.assertIn(word, said.getvalue())

    def test_a_log_that_stops_taking_lines_hides_neither_a_stored_file_nor_a_delivered_one(self):
        """With the line after the file was stored refused, the receiver said nothing of the file it had, and the sender
        never got the word; with the line after the sender got the word refused, send ended with an error for a file
        that was delivered (the release check of 11 December 2026)."""
        log = TransferLog(self.root / "mottak.jsonl", "receive", "Kari", "K" * 43)
        log.event("start")
        link = Mock(partner="Kari", key="peer")
        link.settle.return_value = []
        link.wait.side_effect = [self.offer, self.packet]
        addon = Mock()
        addon.call.side_effect = [self.offer, {"path": str(self.dest / self.offer["name"]), "receipt": files.control("saved", self.offer)}]
        # In receive the lines are offer_received, approved, saved_local and receipt_sent: the third is refused.
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as said, self.refusing({3}):
            self.assertIs(receive_file(link, addon, self.dest, 5, rules=accept_rules.parse_rules(["name=måling.csv"]), log=log), True)
        self.assertIn("Saved and checked", out.getvalue())
        self.assertEqual([c.args[0]["kind"] for c in link.send.call_args_list], ["accept", "saved"])
        self.assertIn("saved_local", said.getvalue())
        log = TransferLog(self.root / "sending.jsonl", "send", "Kari", "K" * 43)
        log.event("start")
        link = Mock(partner="Kari")
        link.wait.side_effect = [files.control("accept", self.offer), files.control("saved", self.offer)]
        addon = Mock()
        addon.call.side_effect = [self.offer, self.packet]
        # In send they are offer_sent, accepted, data_sent and saved_receipt: the fourth is refused.
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as said, self.refusing({4}):
            self.assertIs(send_file(link, addon, self.source, 5, log=log), True)
        self.assertIn("Received by Kari", out.getvalue())
        self.assertIn("saved_receipt", said.getvalue())


class VectorTests(unittest.TestCase):
    """vectors/format1.json is what this edition writes: the file the Node and PHP editions and the browser core meet."""

    def test_the_format_1_vectors_are_what_this_edition_writes(self):
        import subprocess
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / "format1.json"
            ran = subprocess.run([sys.executable, "-I", "-X", "utf8", str(ROOT / "vectors" / "make_format1_vectors.py"),
                                  str(ROOT / "python" / "src"), str(out)], capture_output=True, text=True, timeout=120)
            self.assertEqual(ran.returncode, 0, ran.stderr)
            for kept in (ROOT / "vectors" / "format1.json", ROOT / "python" / "src" / "aamio_files" / "format1.json"):
                self.assertEqual(out.read_bytes(), kept.read_bytes(),
                                 "%s is not what this edition writes: run vectors/make_format1_vectors.py" % kept.name)

    def test_the_program_writes_utf_8_on_a_pipe_as_on_a_console(self):
        """A partner and a file may have a name in any script, and the program prints both. Where Python would write the
        code page of the system, as on Windows, or plain ASCII, the bytes are UTF-8 all the same."""
        import subprocess
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "LANG", "LC_ALL", "LC_CTYPE")}
        # The same imports as this test, the core of this tree among them: the program reads the core before its options.
        env["PYTHONPATH"] = os.pathsep.join([str(ROOT / "python" / "src")] + [entry for entry in sys.path if entry])
        env["PYTHONIOENCODING"] = "ascii:backslashreplace"  # what the program starts with, whatever system this is
        name = "måling-日本.csv"
        code = ("import sys; from aamio_files import transfer; name = %a; "
                "transfer.run = lambda: (print('Received by ' + name), print('Skipped ' + name, file=sys.stderr)) and 0; "
                "transfer.main()" % name)
        ran = subprocess.run([sys.executable, "-c", code], capture_output=True, env=env, timeout=60)
        self.assertEqual(ran.stdout.strip(), ("Received by " + name).encode("utf-8"), ran.stderr[:400])
        self.assertEqual(ran.stderr.strip(), ("Skipped " + name).encode("utf-8"))


if __name__ == "__main__":
    unittest.main()

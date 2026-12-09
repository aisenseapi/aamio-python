import base64
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python" / "src"))
sys.path.insert(0, str(ROOT))
from aamio_files import files
from aamio_files.process import handle
from aamio_files.transfer import Link, TransferError, send_file
from types import SimpleNamespace
from unittest.mock import Mock, patch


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
        link = Link(FakeRuntime(), "PC", SimpleNamespace(label="inbox", w="a"*20, after=0, instance="test"), 10)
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

    def test_unconfirmed_storage(self):
        link = Mock(partner="Kari")
        link.wait.side_effect = [files.control("accept", self.offer), TransferError("tidsavbrudd")]
        addon = Mock()
        addon.call.side_effect = [self.offer, self.packet]
        with self.assertRaisesRegex(TransferError, "Lagring er ubekreftet"):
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
                    with self.assertRaisesRegex(TransferError, "Tidsavbrudd"):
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


if __name__ == "__main__":
    unittest.main()

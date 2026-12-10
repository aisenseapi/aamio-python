import base64
from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import math
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python" / "src"))
sys.path.insert(0, str(ROOT))
from aamio_files import accept_rules, files
from aamio_files.process import handle
from aamio_files.transfer import (SMALL_CONTENT, CarriedLink, ChannelGone, Link, Refused, TransferError, carried_size, main,
                                  receive_file, send_file)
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
        for label, advice in (("inbox", "på nytt"), ("files-1", "--open-channel")):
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
        for error, code in ((ChannelGone("Kanalen er borte."), 3), (TransferError("Noe annet gikk galt."), 1)):
            with self.subTest(code=code), patch("aamio_files.transfer.run", side_effect=error), \
                    redirect_stderr(io.StringIO()) as said:
                self.assertEqual(main(), code)
                self.assertIn(str(error), said.getvalue())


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
        with self.clocked(), self.assertRaisesRegex(TransferError, "Tidsavbrudd"):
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
        self.assertIn("ikke sendt", done.out)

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

        self.assertEqual(decide("name=rapport-*.txt"), (True, "regel 1 passet"))
        self.assertEqual(decide("name=x.txt", "sha256=" + "a" * 64), (True, "regel 2 passet"))
        self.assertEqual(decide("name=rapport-?.txt,max-bytes=100,sha256=" + "a" * 64), (True, "regel 1 passet"))
        for rules in (("name=rapport-*.txt,max-bytes=99",), ("name=Rapport-*.txt",), ("sha256=" + "b" * 64,),
                      ("name=rapport-*.txt,sha256=" + "b" * 64,), ("name=rapport-?.txt,max-bytes=99", "name=*.csv")):
            with self.subTest(rules=rules):
                ok, why = decide(*rules)
                self.assertFalse(ok)
                self.assertTrue(why.startswith("ingen regel passet"), why)


class Consent(TransferBase):
    def receive(self, rules=(), answer="ja"):
        link = Mock(partner="Kari", key="peer")
        link.wait.side_effect = [self.offer, self.packet]
        addon = Mock()
        stored = {"path": str(self.dest / self.offer["name"]), "receipt": files.control("saved", self.offer)}
        addon.call.side_effect = [self.offer, stored]
        confirm = Mock(return_value=answer)
        log = Recorder()
        with redirect_stdout(io.StringIO()) as out:
            result = receive_file(link, addon, self.dest, 5, confirm=confirm, rules=list(rules), log=log)
        return SimpleNamespace(result=result, sent=[c.args[0]["kind"] for c in link.send.call_args_list],
                               confirm=confirm, log=log, out=out.getvalue())

    def test_a_rule_answers_for_the_owner_and_an_offer_no_rule_fits_is_declined(self):
        took = self.receive(accept_rules.parse_rules(["name=*.txt", "name=m*.csv,max-bytes=100"]))
        self.assertEqual((took.result, took.sent), (True, ["accept", "saved"]))
        took.confirm.assert_not_called()
        self.assertIn("regel 2", took.out)
        refused = self.receive(accept_rules.parse_rules(["name=m*.csv,max-bytes=7"]), answer="ja")
        self.assertEqual((refused.result, refused.sent), (False, ["decline"]))
        refused.confirm.assert_not_called()

    def test_without_rules_the_owner_is_asked_as_before(self):
        for answer, expected in (("ja", ["accept", "saved"]), ("nei", ["decline"])):
            with self.subTest(answer=answer):
                asked = self.receive(answer=answer)
                asked.confirm.assert_called_once()
                self.assertEqual(asked.sent, expected)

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
        link.wait.side_effect = [self.offer, self.packet]
        addon = Mock()
        addon.call.side_effect = [self.offer, {"path": str(self.dest / self.offer["name"]), "receipt": files.control("saved", self.offer)}]
        link.describe.return_value = "Via: lora, omtrent 9 s"
        with redirect_stdout(io.StringIO()) as said:
            receive_file(link, addon, self.dest, 5, rules=accept_rules.parse_rules(["name=måling.csv"]))
        link.phase_seconds.assert_called_once_with(5, self.offer["size"])
        self.assertIs(link.wait.call_args_list[1].args[1], link.phase_seconds.return_value)
        self.assertIn("Via: lora, omtrent 9 s", said.getvalue())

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
    """A transport service as the core has it: started, asked what a route takes, and what came, taken one by one."""
    def __init__(self, sealed=True, max_content=62583, seconds_per_byte=0.0):
        self.started, self.asked, self.pending, self.took = 0, [], [], []
        self.route = {"via": "lora", "profile": "sealed" if sealed else "open", "sealed": sealed,
                      "max_content": max_content, "frame": 255}
        self.seconds_per_byte = seconds_per_byte

    def start(self, background=True, offer=None):
        self.started += 1

    def limits(self, pk, size=0, wait=30):
        self.asked.append(size)
        return dict(self.route, seconds=size * self.seconds_per_byte)

    def entries(self, skip=()):
        return [entry for entry in self.pending if entry["mark"] not in self.took]

    def taken(self, keys):
        self.took.extend(keys)


def carried(frame, mark, key="peer", encrypted=True, data=None):
    return {"channel": "lora", "w": None, "seq": None, "verified": True, "signed": True, "encrypted": encrypted, "replay": False,
            "from_key": key, "via": "lora", "mark": mark,
            "body": {"from": "abcd1234", "text": "aamio-files " + frame["kind"], "data": data or {"files": frame}}}


class Carried(TransferBase):
    def link(self, service=None, status="confirmed", max_seconds=600):
        rt = a_runtime(self.root, a_channel("a" * 20))
        rt.transport_service.return_value = service or FakeService()
        rt.send.return_value = {"status": status, "via": "lora"}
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

        service = ServiceOfAnOldCore()
        rt = a_runtime(self.root, a_channel("a" * 20))
        rt.transport_service.return_value = service
        with self.assertRaises(TransferError) as stopped:
            CarriedLink(rt, {"key": "peer", "name": "Kari"}, 10, 600)
        said = str(stopped.exception)
        self.assertIn("aamio 0.7.10", said)
        self.assertIn("aamio %s" % aamio.__version__, said)
        self.assertIn(os.path.dirname(os.path.abspath(aamio.__file__)), said)
        self.assertIn("Ingenting er sendt eller tatt imot.", said)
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
        with self.clocked(), self.assertRaisesRegex(TransferError, "Tidsavbrudd"):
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
        with redirect_stdout(io.StringIO()), self.assertRaisesRegex(Refused, "forseglet"):
            link.before_offer(self.offer)

    def test_a_transfer_slower_than_the_owner_allows_stops_before_the_offer(self):
        offer = self.big()
        service = FakeService(seconds_per_byte=0.05)
        expected = 0.05 * (carried_size(offer["size"]) + 3 * SMALL_CONTENT)
        rt, link = self.link(service, max_seconds=600)
        with redirect_stdout(io.StringIO()), self.assertRaises(Refused) as stopped:
            link.before_offer(offer)
        self.assertIn("--max-seconds", str(stopped.exception))
        self.assertIn(str(round(expected)), str(stopped.exception))
        rt, link = self.link(FakeService(seconds_per_byte=0.05), max_seconds=math.ceil(expected))
        with redirect_stdout(io.StringIO()) as said:
            link.before_offer(offer)
        self.assertIn(str(round(expected)), said.getvalue())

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
        with patch("aamio_files.transfer.run", side_effect=Refused("For stor for lora.")), \
                redirect_stderr(io.StringIO()) as said:
            self.assertEqual(main(), 2)
        self.assertIn("For stor for lora.", said.getvalue())


class FieldTest(CommandBase):
    """What the field test of 9 December found, held."""

    def test_the_host_runs_where_the_core_runs_the_add_on_enabled_or_named_in_aamio_addons(self):
        self.assertEqual(self.cli("receive", "Kari", str(self.dest)).code, 0)
        done = self.cli("receive", "Kari", str(self.dest), running=("domain",))
        self.assertEqual(done.code, ("usage", 2))
        self.assertIn("aamio addon enable files", done.err)
        done.made.assert_not_called()

    def test_a_refusal_of_the_add_on_is_said_in_norwegian_and_an_unknown_one_as_it_came(self):
        from aamio_files.transfer import Addon
        for reason, fix, said in (("file_limit", "Select a regular file of at most 16384 bytes.", "Velg en vanlig fil på høyst 16384 byte"),
                                  ("invalid_name", "Use a short filename with letters.", "Bruk et kort filnavn"),
                                  ("content_changed", "The contents do not match.", "Innholdet stemmer ikke"),
                                  ("name_in_use", "Check the destination file.", "Ingen fil ble overskrevet"),
                                  ("something_new", "A fix the host does not know.", "A fix the host does not know.")):
            with self.subTest(reason=reason):
                answer = subprocess_result(2, json.dumps({"reason": reason, "fix": fix}))
                with patch("aamio_files.transfer.subprocess.run", return_value=answer), self.assertRaises(TransferError) as refused:
                    Addon(self.root).call("offer", self.source)
                self.assertIn(said, str(refused.exception))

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
        link.wait.side_effect = [self.offer, self.packet]
        addon = Mock()
        addon.call.side_effect = [self.offer, {"path": str(self.dest / self.offer["name"]), "receipt": files.control("saved", self.offer)}]
        with redirect_stdout(io.StringIO()):
            receive_file(link, addon, self.dest, 5, rules=accept_rules.parse_rules(["name=måling.csv"]))
        names = [call[0] for call in link.method_calls]
        self.assertLess(names.index("start_fresh"), names.index("wait"))

    def test_the_estimate_is_said_as_the_least_time_the_medium_needs(self):
        rt, link = Carried.link(self, FakeService(seconds_per_byte=0.01))
        with redirect_stdout(io.StringIO()) as said:
            link.before_offer(self.offer)
        self.assertIn("minst", said.getvalue())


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


if __name__ == "__main__":
    unittest.main()

"""Storage and protocol boundary tests. No network, temporary user choices only."""
from contextlib import redirect_stderr
import io
import os
import sys
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from aamio_files import files, transfer
from aamio_files.transfer import frame_of
from aamio_files.v2 import protocol, route, journal
from aamio_files.v2.client import Sender, record, progress
from aamio_files.v2.protocol import Refusal, offer, part, digest


class Local:
    own, peer = "alice", "bob"

    def __init__(self, receiver):
        self.receiver = receiver
        self.sent = []

    def call(self, kind, body):
        self.sent.append(kind)
        return self.receiver.handle(kind, body)

    def check_plan(self, item, packet):
        pass


class Files(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name) / "private"
        self.home.mkdir()
        self.source = Path(folder.name) / "src"
        self.out = Path(folder.name) / "dest"
        self.source.mkdir()
        self.out.mkdir()
        self.root = self.out / ".aamio-files-v2"
        self.db = self.root / "received.sqlite3"
        self.receiver = journal.Receiver(self.out, "bob", "alice", ["*.bin", "*.csv"])
        self.link = Local(self.receiver)
        self.sender = Sender(self.link, self.home)
        self.data = bytes(range(256)) * 8
        self.file = self.source / "a.bin"
        self.file.write_bytes(self.data)
        self.final = self.out / "a.bin"
        self.item = offer("alice", "bob", "a.bin", self.data, 512)

    def begin(self):
        self.assertEqual(self.receiver.handle("offer", self.item)["next"], 0)

    def block(self, i, **changes):
        packet = dict(part(self.item, i, self.data), **changes)
        return self.receiver.handle("part", dict(record(self.item), part=packet))

    def test_v2_requires_explicit_selection_and_separate_options(self):
        attempts = [
            ["send", "peer", "x", "--chunk", "512"],
            ["send", "peer", "x", "--pause-after", "2"],
            ["send", "peer", "x", "--v2", "--chunk", "32"],
            ["send", "peer", "x", "--v2", "--reply-to", "a" * 20],
            ["receive", "peer", "y", "--allow", "*.txt"],
            ["receive", "peer", "y", "--v2"],
            ["receive", "peer", "y", "--v2", "--allow", "*.txt", "--open-channel"],
            ["receive", "peer", "y", "--v2", "--allow", "*.txt", "--accept-if", "name=*.csv"],
            ["receive", "peer", "y", "--v2", "--allow", "*.txt", "--max-bytes", "1048577"],
            ["--log", "result", "list", "peer"],
            ["--channel", "other", "status", "peer", "0" * 32],
            ["sync", "peer", "src", "--apply"],
            ["sync", "peer", "src", "--select", "*.txt", "--apply"],
            ["sync", "peer", "src", "--select", "*.txt", "--app"],
            ["sync", "peer", "src", "--select", "*.txt", "--dry-run", "--plan-sha256", "a" * 64],
            ["sync", "peer", "src", "--select", "*.txt", "--apply", "--plan-sha256", "a" * 63],
            ["sync", "peer", "src", "--select", "*.txt", "--chunk", "20"],
            ["resume", "peer", "x", "0" * 32, "--max-seconds", "0"],
            ["resume", "peer", "x", "0" * 32, "--single"],
            ["sync", "peer", "src", "--select", "*.txt", "--apply", "--dry-run"],
        ]
        with patch("aamio_files.v2.cli.run") as ran:
            for attempt in attempts:
                with self.subTest(attempt=attempt), patch.object(sys, "argv", ["aamio-files", *attempt]), \
                        redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                    transfer.main()
                self.assertEqual(error.exception.code, 2)
            ran.assert_not_called()

    def test_dash_prefixed_partner_key_is_a_positional_in_all_commands(self):
        key = "-" + "x" * 41 + "A"
        attempts = [
            ["send", key, key, "--v2"],
            ["receive", key, key, "--v2", "--allow", "*.txt"],
            ["resume", key, key, "0" * 32],
            ["status", key, "0" * 32],
            ["list", key],
            ["sync", key, key, "--select", "*.txt", "--dry-run"],
        ]
        for attempt in attempts:
            with self.subTest(mode=attempt[0]), patch.object(sys, "argv", ["aamio-files", *attempt]), \
                    patch("aamio_files.v2.cli.execute", return_value=0) as execute:
                self.assertEqual(transfer.main(), 0)
                args = execute.call_args.args[0]
                self.assertEqual(args.partner, key)
                for name in ("directory", "file"):
                    if hasattr(args, name):
                        self.assertEqual(getattr(args, name), Path(key))

    def test_v1_boundaries_unchanged(self):
        for size in (0, 16384, 16385):
            self.file.write_bytes(bytes(size))
            if size > 16384:
                with self.assertRaises(files.Invalid):
                    files.offer(self.file)
            else:
                self.assertEqual(files.offer(self.file)["size"], size)
            result = self.sender.send(self.file)
            self.assertEqual((result["state"], self.final.stat().st_size), ("saved", size))
            self.final.unlink()

    def test_v1_and_v2_ignore_each_other_and_bad_identity(self):
        msg = route.request("offer", self.item)
        entry = dict(verified=True, signed=True, encrypted=True, from_key="alice", body={"data": {"files": msg}})
        self.assertEqual(route.extract(entry, "alice"), msg)
        self.assertIsNone(frame_of(entry, "alice", ["offer"], None))
        self.assertIsNone(route.extract(entry, "carol"))
        for k in ("verified", "signed", "encrypted", "replay", "replay_unknown"):
            self.assertIsNone(route.extract(dict(entry, **{k: k.startswith("replay")}), "alice"))
        msg["v"] = 1
        self.assertIsNone(route.extract(entry, "alice"))
        entry["body"]["data"]["files"] = files.offer(self.file)
        self.assertIsNone(route.extract(entry, "alice"))

    def test_unverified_control_never_means_saved(self):
        self.assertEqual(progress(self.item, dict(journal.receipt(self.item), sha256="0" * 64))["state"], "unknown")
        with self.assertRaises(Refusal):
            progress(self.item, {"state": "accept", "next": 1, "manifest": "0" * 64})

    def test_identity_expiry_rule_and_no_request_for_unknown(self):
        for bad in (dict(sender="carol"), dict(receiver="carol"), dict(expires=int(time.time())-1),
                    dict(count=False), dict(size=protocol.MAX_FILE+1), dict(name="../elsewhere"),
                    dict(name="no.txt"), dict(name="COM1.bin"), dict(width=0)):
            with self.subTest(bad=bad), self.assertRaises(Refusal):
                self.receiver.handle("offer", dict(self.item, **bad))
        self.assertEqual(self.receiver.handle("status", record(self.item))["state"], "unknown")
        self.assertFalse(self.db.exists())

    def test_refuse_changed_agreement_and_wrong_sender(self):
        self.begin()
        with self.assertRaisesRegex(Refusal, "wrong_agreement"):
            self.receiver.handle("offer", dict(self.item, name="b.bin"))
        with self.assertRaisesRegex(Refusal, "wrong_agreement"):
            journal.Receiver(self.out, "bob", "other", ["*.bin"]).handle("status", record(self.item))

    def test_duplicate_out_of_order_and_corruption(self):
        self.begin()
        self.assertEqual(self.block(2)["next"], 0)
        self.assertEqual(self.block(0)["next"], 1)
        self.assertEqual(self.block(0)["next"], 1)
        with self.assertRaisesRegex(Refusal, "conflicting_part"):
            self.block(0, **part(self.item, 0, b"x" * len(self.data)))
        for wrong in ({"hash": "0" * 64}, {"index": True}, {"index": 4}, {"base64": "bad"}):
            with self.assertRaises(Refusal):
                self.block(1, **wrong)
        self.assertEqual(self.block(1)["next"], 3)
        self.assertFalse(self.final.exists())
        self.assertEqual(self.block(3), journal.receipt(self.item))
        self.assertEqual(self.final.read_bytes(), self.data)

    def test_late_conflicting_part_is_refused(self):
        self.begin()
        for i in range(4):
            self.block(i)
        self.assertEqual(self.block(1), journal.receipt(self.item))
        with self.assertRaisesRegex(Refusal, "conflicting_part"):
            self.block(1, **part(self.item, 1, bytes(len(self.data))))

    def test_local_history_and_private_home(self):
        paused = self.sender.send(self.file, pause=1, width=512)
        self.assertEqual(journal.history(self.home, "alice", "bob")[0]["last_seen"], "partial")
        self.assertFalse(journal.history(self.home, "alice", "other"))
        self.sender.send(self.file, resume=paused["id"])
        self.assertEqual(journal.history(self.home, "alice", "bob")[0]["last_seen"], "saved")
        with self.assertRaisesRegex(Refusal, "home_is_private"):
            self.sender.sync(self.home, ["*.bin"])
        with self.assertRaisesRegex(Refusal, "home_is_private"):
            self.sender.send(self.home / "key")

    def test_final_digest_checked_independently(self):
        self.item.update(sha256="0" * 64)
        self.begin()
        for i in range(3):
            self.block(i)
        with self.assertRaisesRegex(Refusal, "bad_file"):
            self.block(3)
        self.assertFalse(self.final.exists())

    def test_verify_staging_on_restart(self):
        self.begin()
        self.block(0)
        self.block(1)
        db = sqlite3.connect(self.db)
        with db:
            db.execute("UPDATE parts SET data=zeroblob(512) WHERE idx=0")
        db.close()
        self.assertEqual(self.receiver.handle("resume", record(self.item))["next"], 0)
        self.assertEqual(self.block(0)["next"], 2)

    def test_status_cannot_materialize_a_file(self):
        self.begin()
        for i in range(3):
            self.block(i)
        with patch.object(journal, "publish", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.block(3)
        self.assertEqual(self.receiver.handle("status", record(self.item))["state"], "unknown")
        self.assertFalse(self.final.exists())
        self.assertEqual(self.receiver.handle("resume", record(self.item)), journal.receipt(self.item))
        self.assertEqual(self.final.read_bytes(), self.data)

    def test_missing_staged_payload_requests_that_part_again(self):
        self.begin()
        self.block(0)
        self.block(1)
        db = sqlite3.connect(self.db)
        try:
            with db:
                db.execute("UPDATE parts SET data=NULL WHERE idx=0")
                db.execute("UPDATE parts SET data='broken' WHERE idx=1")
        finally:
            db.close()
        self.assertEqual(self.receiver.handle("status", record(self.item))["next"], 0)
        self.assertFalse(self.final.exists())
        for i in range(3):
            self.assertEqual(self.block(i)["next"], i + 1)
        self.assertEqual(self.block(3)["state"], "saved")
        self.assertEqual(self.final.read_bytes(), self.data)

    def test_fifth_offer_refused_until_resume_other_partner_unaffected(self):
        pending = [self.sender.send(self.file, pause=1, width=512) for _ in range(4)]
        self.assertEqual([item["state"] for item in pending], ["paused"] * 4)
        with self.assertRaisesRegex(Refusal, "quota"):
            self.sender.send(self.file)
        other = journal.Receiver(self.out, "bob", "carol", ["*.bin"])
        self.assertEqual(other.handle("offer", offer("carol", "bob", "b.bin", self.data))["next"], 0)
        done = self.sender.send(self.file, resume=pending[0]["id"])
        self.assertEqual((done["state"], done["parts"]), ("saved", [1, 2, 3]))
        self.assertEqual(self.sender.send(self.file, pause=1, width=512)["state"], "paused")
        self.assertEqual(self.sender.lookup(pending[1]["id"])["next"], 1)

    def test_real_size_and_part_limits(self):
        self.file.write_bytes(bytes(range(256)) * 4096)
        with self.assertRaisesRegex(Refusal, "too_large"):
            self.sender.send(self.file, width=2048)
        self.assertFalse(self.link.sent)
        result = self.sender.send(self.file, width=4096)
        self.assertEqual((result["state"], result["parts"]), ("saved", list(range(256))))
        self.assertEqual(self.final.read_bytes(), self.file.read_bytes())

    def test_quota_guidance_on_single_and_batch_results(self):
        from aamio_files.v2 import cli
        for result in ({"state": "quota"}, {"state": "review", "files": [{"state": "quota"}]}):
            with patch.object(cli, "run", return_value=result), patch.object(cli, "report") as report, \
                    patch("builtins.print"):
                self.assertEqual(cli.execute(None), 2)
                hint = report.call_args.args[0]["hint"]
                for command in ("list", "status", "resume"):
                    self.assertIn(command, hint)

    def test_crash_after_publish_before_receipt(self):
        self.begin()
        for i in range(3):
            self.block(i)
        def crash(*args):
            protocol.publish(*args)
            raise OSError("interruption")
        with patch.object(journal, "publish", side_effect=crash), self.assertRaises(OSError):
            self.block(3)
        before = self.final.stat()
        with patch.object(journal, "publish") as writer:
            self.assertEqual(self.receiver.handle("status", record(self.item)), journal.receipt(self.item))
            writer.assert_not_called()
        self.assertEqual((self.final.stat().st_ino, self.final.stat().st_mtime_ns), (before.st_ino, before.st_mtime_ns))
        self.assertEqual(self.final.read_bytes(), self.data)

    def test_expiry_and_quota_never_remove_target(self):
        self.begin()
        other = dict(self.item, id="0" * 32)
        with patch.object(journal, "PER_PARTNER", 1), self.assertRaisesRegex(Refusal, "quota"):
            self.receiver.handle("offer", other)
        for i in range(4):
            self.block(i)
        with patch.object(time, "time", return_value=time.time() + 9 * protocol.DAY):
            self.assertEqual(self.receiver.handle("status", record(self.item))["state"], "unknown")
        self.assertEqual(self.final.read_bytes(), self.data)

    def test_changed_source_cannot_resume(self):
        paused = self.sender.send(self.file, pause=2, width=512)
        self.file.write_bytes(b"changed")
        with self.assertRaisesRegex(Refusal, "changed"):
            self.sender.send(self.file, resume=paused["id"])
        self.assertFalse(self.final.exists())

    def test_status_unknown_requires_no_resend(self):
        paused = self.sender.send(self.file, pause=2, width=512)
        self.db.unlink()
        self.link.sent.clear()
        self.assertEqual(self.sender.send(self.file, resume=paused["id"])["state"], "unknown")
        self.assertEqual(self.link.sent, ["resume"])
        self.assertFalse(self.final.exists())

    def test_preview_no_write_no_delete_conflict_too_large(self):
        (self.source / "size.bin").write_bytes(bytes(protocol.MAX_FILE + 1))
        (self.source / "other.csv").write_bytes(b"new")
        (self.out / "Other.csv").write_bytes(b"old")
        (self.out / "keep.csv").write_bytes(b"keep")
        plan = self.sender.sync(self.source, ["*.csv", "*.bin"])
        self.assertEqual({r["state"] for r in plan["files"]}, {"new", "conflict", "too_large"})
        self.assertFalse(self.root.exists())
        result = self.sender.sync(self.source, ["*.bin", "*.csv"], apply=True, plan_sha256=plan["plan_sha256"])
        self.assertEqual(result["payload_bytes"], len(self.data))
        self.assertEqual((self.out / "Other.csv").read_bytes(), b"old")
        self.assertEqual((self.out / "keep.csv").read_bytes(), b"keep")
        token = self.sender.sync(self.source, ["*.bin"])["plan_sha256"]
        self.assertEqual(self.sender.sync(self.source, ["*.bin"], True, plan_sha256=token)["payload_bytes"], 0)

    def test_partial_batch_preserves_completed_rows(self):
        (self.source / "b.bin").write_bytes(b"b")
        (self.source / "c.bin").write_bytes(b"c")
        preview = self.sender.sync(self.source, ["*.bin"])
        original = self.sender.send

        def send(path, **kwargs):
            if path.name == "b.bin":
                raise transfer.TransferError("lost receipt")
            return original(path, **kwargs)

        with patch.object(self.sender, "send", side_effect=send):
            result = self.sender.sync(self.source, ["*.bin"], True, plan_sha256=preview["plan_sha256"])
        self.assertEqual(result["state"], "unknown")
        self.assertEqual(result["payload_bytes"], len(self.data))
        self.assertEqual([row["state"] for row in result["files"]], ["saved", "unknown", "not_attempted"])
        self.assertEqual(self.final.read_bytes(), self.data)
        self.assertFalse((self.out / "c.bin").exists())

    def test_required_plan_and_empty_selection_stop_before_probe(self):
        with self.assertRaisesRegex(Refusal, "plan_required"):
            self.sender.sync(self.source, ["*.bin"], True)
        with self.assertRaisesRegex(Refusal, "empty_selection"):
            self.sender.sync(self.source, ["*.none"])
        self.assertEqual(self.link.sent, [])

    def test_stale_receipt_never_recreates_target(self):
        result = self.sender.send(self.file)
        self.assertEqual(result["state"], "saved")
        self.final.unlink()
        self.assertEqual(self.sender.lookup(result["id"])["state"], "unknown")
        self.assertEqual(self.sender.send(self.file, resume=result["id"])["state"], "unknown")
        self.assertFalse(self.final.exists())
        self.final.write_bytes(b"other")
        self.assertEqual(self.sender.lookup(result["id"])["state"], "conflict")
        self.assertEqual(self.final.read_bytes(), b"other")

    def test_sync_uses_width_and_surfaces_unknown_result(self):
        token = self.sender.sync(self.source, ["*.bin"], width=512)["plan_sha256"]
        with patch.object(self.sender, "send", return_value={"state": "unknown", "payload_bytes": 0}) as send:
            result = self.sender.sync(self.source, ["*.bin"], apply=True, width=512, plan_sha256=token)
            self.assertEqual(send.call_args.kwargs["width"], 512)
            self.assertEqual(result["state"], "unknown")
        self.assertEqual(self.sender.sync(self.source, ["*.bin"], True, 512, token)["files"][0]["parts"], list(range(4)))

    def test_separate_part_tokens_have_independent_transport_retries(self):
        link = transfer.CarriedLink.__new__(transfer.CarriedLink)
        link.again, link.partner = set(), "bob"
        first = route.request("part", {})
        with patch.object(link, "send") as send, redirect_stderr(io.StringIO()):
            link.send_again(first, "not_stored")
            link.send_again(route.request("part", {}), "not_stored")
            with self.assertRaises(transfer.TransferError):
                link.send_again(first, "not_stored")
            self.assertEqual(send.call_count, 2)

    def test_reject_hard_linked_journal(self):
        self.root.mkdir()
        other = self.home / "private.db"
        other.write_bytes(b"keep")
        os.link(other, self.db)
        with self.assertRaisesRegex(Refusal, "unsafe_journal"):
            self.begin()
        self.assertEqual(other.read_bytes(), b"keep")

    def test_reviewed_plan_survives_restart_and_pattern_order(self):
        preview = self.sender.sync(self.source, ["*.bin", "*.csv"])
        token = preview["plan_sha256"]
        self.assertRegex(token, "^[0-9a-f]{64}$")
        self.assertFalse(self.root.exists())
        again = Sender(self.link, self.home)
        result = again.sync(self.source, ["*.csv", "*.bin"], True, plan_sha256=token)
        self.assertEqual(result["plan_sha256"], token)
        self.assertEqual(result["payload_bytes"], len(self.data))
        self.assertEqual(self.final.read_bytes(), self.data)
        self.link.sent.clear()
        stale = again.sync(self.source, ["*.csv", "*.bin"], True, plan_sha256=token)
        self.assertEqual((stale["reason"], stale["payload_bytes"]), ("plan_changed", 0))
        self.assertEqual(self.link.sent, ["probe"])

    def test_changed_selection_or_peer_never_leaks_probe_or_issues_offer(self):
        token = self.sender.sync(self.source, ["*.bin"])["plan_sha256"]
        self.link.sent.clear()

        def blocked(pattern="*.bin", directory=None, width=8192):
            with self.assertRaisesRegex(Refusal, "plan_changed"):
                self.sender.sync(directory or self.source, [pattern], True, width, token)
            self.assertEqual(self.link.sent, [])

        self.file.write_bytes(b"x" * len(self.data))
        blocked()
        self.file.unlink()
        blocked()
        self.file.write_bytes(self.data)
        blocked(pattern="a.bin")
        blocked(width=512)
        other = self.source.parent / "other"
        other.mkdir()
        (other / self.file.name).write_bytes(self.data)
        blocked(directory=other)
        with patch.object(self.link, "peer", "mallory"):
            blocked()
        with patch.object(self.link, "own", "mallory"):
            blocked()
        (self.source / "unreviewed.bin").write_bytes(b"other")
        blocked()
        self.assertFalse(self.root.exists())

    def test_change_while_waiting_for_probe_aborts_full_selection(self):
        later = self.source / "z.bin"
        later.write_bytes(b"original")
        token = self.sender.sync(self.source, ["*.bin"])["plan_sha256"]
        self.link.sent.clear()
        real = self.link.call

        def changing(kind, body):
            reply = real(kind, body)
            if body["name"] == later.name:
                later.write_bytes(b"changed")
            return reply

        with patch.object(self.link, "call", side_effect=changing):
            result = self.sender.sync(self.source, ["*.bin"], True, plan_sha256=token)
        self.assertEqual(result["reason"], "plan_changed")
        self.assertEqual(self.link.sent, ["probe", "probe"])
        self.assertFalse(self.root.exists())

    def test_change_at_second_destination_cancels_first_offer(self):
        (self.source / "z.bin").write_bytes(b"original")
        token = self.sender.sync(self.source, ["*.bin"])["plan_sha256"]
        self.link.sent.clear()
        (self.out / "z.bin").write_bytes(b"keep")
        result = self.sender.sync(self.source, ["*.bin"], True, plan_sha256=token)
        self.assertEqual((result["state"], result["reason"]), ("refused", "plan_changed"))
        self.assertFalse(self.final.exists())
        self.assertEqual((self.out / "z.bin").read_bytes(), b"keep")
        self.assertEqual(self.link.sent, ["probe", "probe"])

    def test_missing_expired_and_evicted_plans_never_fall_back_to_apply(self):
        def refused(token):
            self.link.sent.clear()
            with self.assertRaisesRegex(Refusal, "plan_unknown"):
                self.sender.sync(self.source, ["*.bin"], True, plan_sha256=token)
            self.assertEqual(self.link.sent, [])
        refused("a" * 64)
        with patch.object(journal, "MAX_RECORDS", 1):
            first = self.sender.sync(self.source, ["*.bin"])["plan_sha256"]
            (self.source / "example.csv").write_bytes(b"test")
            second = self.sender.sync(self.source, ["*.csv"])["plan_sha256"]
        refused(first)
        with patch.object(time, "time", return_value=time.time() + protocol.DAY + 1):
            refused(second)
        self.assertFalse(self.root.exists())

    def test_throttle_does_not_sleep_past_timeout(self):
        from collections import deque
        from unittest.mock import Mock
        wire = route.Route.__new__(route.Route)
        wire.link = Mock()
        wire.timeout = 10
        wire.recent = deque([(time.monotonic(), 1)] * 48)
        wire.preflight = Mock()
        with patch.object(route.time, "sleep") as sleep, self.assertRaises(transfer.TransferError):
            wire.send(route.request("finish", {}))
        sleep.assert_not_called()
        wire.link.send.assert_not_called()

    def test_old_part_and_finish_cannot_reach_new_receiver(self):
        from unittest.mock import Mock
        wire = route.Route.__new__(route.Route)
        wire.link = Mock()
        receiver = Mock()
        receiver.handle.return_value = {"state": "unknown"}
        wire.reply = Mock()
        fresh, old = "1" * 32, "0" * 32
        frames = [("open", {}), ("part", {"lease": old}), ("finish", {"lease": old}),
                  ("offer", {}), ("status", {"lease": fresh, "id": "current"}), ("finish", {"lease": fresh})]
        wire.next = Mock(side_effect=[(route.request(k, body), i) for i, (k, body) in enumerate(frames)])
        with patch.object(route.uuid, "uuid4", return_value=Mock(hex=fresh)):
            result = wire.serve(receiver)
        self.assertEqual(result, {"state": "closed", "requests": 1})
        self.assertEqual(wire.reply.call_args_list[0].args[1], {"state": "opened", "lease": fresh})
        receiver.handle.assert_called_once_with("status", {"id": "current"})
        self.assertEqual(wire.link.service.taken.call_count, 6)

    def test_medium_limit_includes_outer_json_and_base64(self):
        packet = route.request("part", dict(record(self.item), part=part(self.item, 0, self.data)))
        wire = route.Route.__new__(route.Route)
        wire.limits = {"max_content": 512}
        self.assertGreater(route.message_size(packet), len(packet["body"]["part"]["base64"]))
        with self.assertRaisesRegex(Refusal, "message_too_large"):
            wire.preflight(packet)

    def test_bound_and_sealed_only(self):
        from unittest.mock import Mock
        runtime = Mock()
        runtime.whoami.return_value = {"key": "alice"}
        runtime._bound_partner.return_value = None
        with self.assertRaisesRegex(Refusal, "transport_required"):
            route.Route(runtime, {"key": "bob"}, 10)
        runtime._bound_partner.return_value = {"name": "bob"}
        with patch.object(route, "CarriedLink") as carrier:
            carrier.return_value.limits.return_value = {"sealed": False}
            with self.assertRaisesRegex(Refusal, "sealed_required"):
                route.Route(runtime, {"key": "bob"}, 10)

    def test_selector_is_only_a_basename_pattern(self):
        with self.assertRaisesRegex(Refusal, "invalid_selection"):
            self.sender.sync(self.source, ["*.bin,max-bytes=100"])
        with self.assertRaisesRegex(Refusal, "invalid_rules"):
            journal.Receiver(self.out, "bob", "alice", ["*.bin,max-bytes=100"])

    def test_hard_linked_private_file_and_replaced_root(self):
        secret = self.home / "key"
        secret.write_bytes(b"not for transfer")
        os.link(secret, self.source / "copy.bin")
        with self.assertRaisesRegex(Refusal, "multiple_links"):
            self.sender.send(self.source / "copy.bin")
        self.out.rename(self.out.with_name("original"))
        self.out.mkdir()
        with self.assertRaisesRegex(Refusal, "directory_changed"):
            self.receiver.handle("offer", self.item)
        self.assertFalse(self.root.exists())

    def test_missing_journal_row(self):
        self.begin()
        db = sqlite3.connect(self.db)
        with db:
            db.execute("DELETE FROM parts WHERE idx=1")
        db.close()
        with self.assertRaisesRegex(Refusal, "journal_damaged"):
            self.receiver.handle("resume", record(self.item))

    def test_bounded_rules_no_side_effects(self):
        with self.assertRaises(Refusal):
            journal.Receiver(self.out, "bob", "alice", [])
        with self.assertRaises(ValueError):
            journal.Receiver(self.out, "bob", "alice", ["*"])
        expect = journal.Receiver(self.out, "bob", "alice", ["*.bin"], 200)
        with self.assertRaisesRegex(Refusal, "too_large"):
            expect.handle("offer", self.item)
        self.assertFalse(self.root.exists())

    def test_refuse_symlinks(self):
        # Mock the classification on systems where creating actual links needs elevated privileges.
        with patch.object(protocol, "plain", return_value=False):
            with self.assertRaisesRegex(Refusal, "unsafe_folder"):
                protocol.snapshot(self.file)
        self.final.write_bytes(self.data)
        with patch.object(protocol, "plain", return_value=False):
            self.assertEqual(protocol.target_state(self.out, self.file.name, len(self.data), digest(self.data)), "conflict")

    def test_destination_race_does_not_clobber(self):
        self.begin()
        for i in range(3):
            self.block(i)
        self.final.write_bytes(b"other content")
        with self.assertRaisesRegex(Refusal, "conflict"):
            self.block(3)
        self.assertEqual(self.final.read_bytes(), b"other content")


if __name__ == "__main__":
    unittest.main()

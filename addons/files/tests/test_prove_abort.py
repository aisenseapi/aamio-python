"""Exercise an installed Files v2 wheel on loopback, with temporary homes only."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest

import test_v2_live

STOP_AFTER_DURABLE_WRITE = """
import json, os
from aamio.carrier import Carrier
from aamio_files.transfer import main
original = Carrier.send
def interrupt(self, partner_pk, session, content, *args, **kwargs):
    key = original(self, partner_pk, session, content, *args, **kwargs)
    frame = json.loads(content).get("data", {}).get("files", {})
    if frame.get("kind") == "part":
        item = self.state.durable["outbox"][key]
        assert item["tries"] == 1
        print("MAX_ATTEMPTS", item["most"], flush=True)
        os._exit(86)
    return key
Carrier.send = interrupt
raise SystemExit(main())
"""

DELAY_AT_PEER = """
import os, time
from pathlib import Path
from aamio_files.v2.journal import Receiver
from aamio_files.transfer import main
saved = Receiver.handle
gate = Path(os.environ["TEST_GATE"])
def hold(self, kind, body):
    if kind == "part":
        gate.touch()
        until = time.monotonic() + 15
        while gate.exists():
            if time.monotonic() >= until:
                raise TimeoutError("test gate")
            time.sleep(0.02)
    return saved(self, kind, body)
Receiver.handle = hold
raise SystemExit(main())
"""


class Abort(unittest.TestCase):
    prepare = test_v2_live.Live.prepare
    core = test_v2_live.Live.core

    def child(self, home, args):
        p = subprocess.Popen([sys.executable, "-B", "-u", *args], env=self.env[home],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf8")
        def stop():
            if p.poll() is None:
                p.kill()
            p.communicate(timeout=10)
        self.addCleanup(stop)
        return p

    def run_case(self, limited, delayed=False):
        self.prepare("lan")
        source = self.source / "sample.bin"
        source.write_bytes(b"x" * 512)
        dest = self.target / source.name
        gate = self.source / ".gate"
        self.env[self.b]["TEST_GATE"] = str(gate)
        listener = ["-c", DELAY_AT_PEER] if delayed else ["-m", "aamio_files"]
        receiver = self.child(self.b, [*listener, "--home", self.b, "--timeout", "30",
                                       "receive", "peer", self.target, "--v2", "--allow", "*.bin"])
        ready = receiver.stderr.readline()
        self.assertIn('"ready"', ready, ready or receiver.stdout.read())
        stop_file = self.source / "stop-sender"
        self.env[self.a]["TEST_STOP_FILE"] = str(stop_file)
        main = [Path(__file__).with_name("stop_at_file.py")] if delayed else ["-c", STOP_AFTER_DURABLE_WRITE]
        sender = self.child(self.a, [*main, "--home", self.a, "--timeout", "12", "send",
                                     "peer", source, "--v2", *(["--single-attempt"] if limited else [])])
        if delayed:
            until = time.monotonic() + 12
            while not gate.exists() and time.monotonic() < until:
                time.sleep(.02)
            self.assertTrue(gate.exists())
            stop_file.touch()
            self.assertEqual(sender.wait(timeout=10), 87)
        out, err = sender.communicate(timeout=30)
        if not delayed:
            self.assertEqual(sender.returncode, 86, (out, err))
            self.assertEqual(out.startswith("MAX_ATTEMPTS 1\n"), limited, out)
        tid = json.loads(err.splitlines()[0])["id"]
        self.assertFalse(dest.exists())
        if delayed:
            gate.unlink()
        other = self.core(self.a, "send", "peer", "unrelated local transfer")
        self.assertEqual(other["status"], "confirmed", other)
        until = time.monotonic() + 2
        while not dest.exists() and time.monotonic() < until:
            time.sleep(.05)
        arrived = dest.exists()
        self.assertIsNone(receiver.poll())
        status = self.child(self.a, ["-m", "aamio_files", "--home", self.a, "--timeout", "12",
                                     "status", "peer", tid])
        out, err = status.communicate(timeout=30)
        self.assertEqual(status.returncode, 0, (out, err))
        answer = json.loads(out)
        print("single_attempt", limited, "already_at_peer", delayed, "file_before_lookup",
              arrived, "state", answer["state"], "next", answer.get("next"), flush=True)
        self.assertEqual(arrived, delayed or not limited)
        if arrived:
            self.assertEqual(answer["state"], "saved")
            self.assertEqual(source.read_bytes(), dest.read_bytes())
        else:
            self.assertEqual((answer["state"], answer["next"]), ("partial", 0))
            self.assertFalse(dest.exists())
            # A status that says the transfer can go on leaves the receiver waiting, and resume goes to the same one
            # (field round 3, 16 December 2026).
            self.assertIsNone(receiver.poll())
            done = self.child(self.a, ["-m", "aamio_files", "--home", self.a, "--timeout", "12",
                                       "resume", "peer", source, tid])
            out, err = done.communicate(timeout=60)
            self.assertEqual(done.returncode, 0, (out, err))
            self.assertEqual(json.loads(out)["state"], "saved")
            self.assertEqual(source.read_bytes(), dest.read_bytes())
        report, other = receiver.communicate(timeout=30)
        self.assertEqual(receiver.returncode, 0, (report, other))

    def test_unrelated_command_replays_default(self):
        self.run_case(False)

    def test_no_requeue_after_process_death(self):
        self.run_case(True)

    def test_already_handed_off_is_not_withdrawn(self):
        self.run_case(True, True)


if __name__ == "__main__":
    unittest.main(verbosity=2)

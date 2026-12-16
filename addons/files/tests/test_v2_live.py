"""End-to-end tests. Temporary homes, real signed & sealed carry, UDP loopback only."""
from contextlib import ExitStack
from importlib.util import find_spec
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest


def ports():
    with ExitStack() as stack:
        sockets = [stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) for _ in range(2)]
        for s in sockets:
            s.bind(("127.0.0.1", 0))
        return [str(s.getsockname()[1]) for s in sockets]


# Fault injection exists in the test only. The receiver has durably committed before this call.
DROP_SAVED = """
import os
from aamio_files import transfer as cli
from aamio_files.v2 import route
send = route.Route.reply
def dropping(self, token, result):
    if result["state"] == "saved":
        if abrupt:
            os._exit(86)
        raise route.TransferError("test dropped saved")
    send(self, token, result)
route.Route.reply = dropping
raise SystemExit(cli.main())
"""


# The second part is in SQLite, but no application-level reply or clean shutdown can happen.
DIE_AFTER_SECOND = """
import os
from aamio_files import transfer as cli
from aamio_files.v2 import route
send = route.Route.reply
def stopping(self, token, result):
    if result["state"] == "accept" and result["next"] == 2:
        os._exit(86)
    send(self, token, result)
route.Route.reply = stopping
raise SystemExit(cli.main())
"""


class Live(unittest.TestCase):
    def prepare(self, medium):
        if find_spec("aamio_" + medium.replace("-", "_")) is None:
            self.skipTest("install aamio-" + medium + " to exercise this transport")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.a, self.b = root / "one", root / "two"
        self.source, self.target = root / "source", root / "dest"
        self.source.mkdir()
        self.target.mkdir()
        one, two = ports()
        self.env = {}
        for home, port, other in [(self.a, one, two), (self.b, two, one)]:
            env = {k: v for k, v in os.environ.items() if not k.startswith("AAMIO_")}
            env.update(AAMIO_HOST="http://127.0.0.1:9", AAMIO_BOARD="http://127.0.0.1:9",
                       NO_PROXY="localhost,127.0.0.1", LOCALAPPDATA=tmp.name, XDG_STATE_HOME=tmp.name,
                       PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", AAMIO_HOME=str(home))
            if medium == "lan":
                env.update(AAMIO_LAN_BIND="127.0.0.1", AAMIO_LAN_PORT=port,
                           AAMIO_LAN_BROADCAST="none", AAMIO_LAN_PEERS="127.0.0.1:" + other)
            else:
                env.update(AAMIO_SIM_PORT=port, AAMIO_SIM_PEERS=other, AAMIO_SIM_RATE="18000",
                           AAMIO_SIM_MAX_FRAME="255", AAMIO_SIM_SEED=port)
            self.env[home] = env
        a = self.core(self.a, "whoami")["key"]
        b = self.core(self.b, "whoami")["key"]
        for h, key in [(self.a, b), (self.b, a)]:
            self.core(h, "partner", "add", "peer", key)
            self.core(h, "addon", "enable", "files")
            self.core(h, "addon", "enable", medium)
            self.core(h, "transport", "bind", "peer", medium)

    def core(self, home, *args):
        p = subprocess.run([sys.executable, "-B", "-m", "aamio", "--home", home, *args],
                           env=self.env[home], capture_output=True, timeout=40, encoding="utf8")
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        return json.loads(p.stdout)

    def pair(self, op, *args, drop=False, die=False, code=0):
        worker = ["-m", "aamio_files"]
        if drop or die == "saved":
            worker = ["-c", f"abrupt = {die == 'saved'}\n" + DROP_SAVED]
        elif die:
            worker = ["-c", DIE_AFTER_SECOND]
        cmd = [sys.executable, "-B", "-u", *worker, "--home", self.b, "--timeout", "32",
               "receive", "peer", self.target, "--v2", "--allow", "*.bin", "--allow", "*.txt"]
        with subprocess.Popen(cmd, env=self.env[self.b], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              encoding="utf8") as receiver:
            ready = receiver.stderr.readline()
            self.assertIn('"ready"', ready, ready + (receiver.stdout.read() if not ready else ""))
            sender = subprocess.run([sys.executable, "-B", "-m", "aamio_files", "--home", self.a,
                                     "--timeout", "5" if drop or die else "32", op, "peer", *args,
                                     *(["--v2"] if op == "send" else [])],
                                    env=self.env[self.a], capture_output=True, timeout=160, encoding="utf8")
            out, err = receiver.communicate(timeout=60)
        report = f"sender: {sender.stdout} {sender.stderr} receiver: {out} {err}"
        self.assertEqual(sender.returncode, code, report)
        self.assertEqual(receiver.returncode, 86 if die else 4 if drop else 0, report)
        if die:
            self.assertEqual(json.loads(sender.stdout)["state"], "unknown", report)
            return json.loads(sender.stderr.splitlines()[0])
        if drop:
            self.assertIn("test dropped saved", out, report)
            return json.loads(sender.stderr.splitlines()[0])
        return json.loads(sender.stdout)

    def sender(self, op, *args):
        done = subprocess.run([sys.executable, "-B", "-m", "aamio_files", "--home", self.a, "--timeout", "32", op, "peer", *args],
                              env=self.env[self.a], capture_output=True, timeout=160, encoding="utf8")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return json.loads(done.stdout)

    def resume(self, medium, pause_closes=False):
        """A pause leaves the receiver waiting: status answers, and resume goes to the same receiver. The pause closed it,
        and status and resume got code 4 until a new receiver was started (field round 3, 16 December 2026). A sender
        before 0.5.0a4 still closes it with its pause, so a mixed pair starts a new receiver for resume."""
        self.prepare(medium)
        path = self.source / "payload.bin"
        path.write_bytes(bytes(range(256)) * 256)
        if pause_closes:
            first = self.pair("send", path, "--pause-after", "3")
            self.assertEqual((first["state"], first["parts"]), ("paused", [0, 1, 2]))
            second = self.pair("resume", path, first["id"])
            self.assertEqual((second["parts"], second["state"]), ([3, 4, 5, 6, 7], "saved"))
            self.assertEqual((self.target / path.name).read_bytes(), path.read_bytes())
            return
        cmd = [sys.executable, "-B", "-u", "-m", "aamio_files", "--home", self.b, "--timeout", "32",
               "receive", "peer", self.target, "--v2", "--allow", "*.bin", "--allow", "*.txt"]
        with subprocess.Popen(cmd, env=self.env[self.b], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              encoding="utf8") as receiver:
            ready = receiver.stderr.readline()
            self.assertIn('"ready"', ready, ready + (receiver.stdout.read() if not ready else ""))
            first = self.sender("send", path, "--pause-after", "3", "--v2")
            self.assertEqual(first["state"], "paused")
            self.assertEqual(first["parts"], [0, 1, 2])
            self.assertFalse((self.target / path.name).exists())
            self.assertIsNone(receiver.poll(), "the pause leaves the receiver waiting for resume")
            status = self.sender("status", first["id"])
            self.assertEqual((status["state"], status["next"]), ("partial", 3))
            listing = subprocess.run([sys.executable, "-B", "-m", "aamio_files", "--home", self.a, "list", "peer"],
                                     env=self.env[self.a], capture_output=True, timeout=30, encoding="utf8")
            self.assertEqual(listing.returncode, 0, listing.stderr + listing.stdout)
            local = json.loads(listing.stdout)["local"]
            self.assertEqual([(row["id"], row["last_seen"]) for row in local], [(first["id"], "partial")])
            second = self.sender("resume", path, first["id"])
            out, err = receiver.communicate(timeout=60)
        self.assertEqual(receiver.returncode, 0, out + err)
        self.assertEqual(second["parts"], [3, 4, 5, 6, 7])
        self.assertEqual(second["state"], "saved")
        self.assertEqual(first["payload_bytes"] + second["payload_bytes"], 65536)
        self.assertEqual((self.target / path.name).read_bytes(), path.read_bytes())
        print(medium, first["payload_bytes"], "+", second["payload_bytes"], "bytes, no part repeated", flush=True)

    def test_lan_resume(self):
        self.resume("lan")

    def test_radio_resume(self):
        self.resume("sim-radio")

    def test_receipt_loss(self):
        self.prepare("lan")
        path = self.source / "lost.txt"
        path.write_bytes(b"committed")
        uncertain = self.pair("send", path, drop=True, code=4)
        target = self.target / path.name
        self.assertEqual(target.read_bytes(), b"committed")
        before = target.stat()
        status = self.pair("status", uncertain["id"])
        self.assertEqual(status["state"], "saved")
        self.assertEqual(status["sha256"], uncertain["sha256"])
        self.assertEqual((target.stat().st_ino, target.stat().st_mtime_ns), (before.st_ino, before.st_mtime_ns))

    def test_receiver_dies_after_commit_before_ack(self):
        self.prepare("lan")
        path = self.source / "interrupted.bin"
        path.write_bytes(bytes(range(256)) * 128)
        interrupted = self.pair("send", path, die=True, code=4)
        self.assertFalse((self.target / path.name).exists())
        # A status that says the transfer can go on leaves the receiver waiting for resume.
        cmd = [sys.executable, "-B", "-u", "-m", "aamio_files", "--home", self.b, "--timeout", "32",
               "receive", "peer", self.target, "--v2", "--allow", "*.bin", "--allow", "*.txt"]
        with subprocess.Popen(cmd, env=self.env[self.b], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              encoding="utf8") as receiver:
            self.assertIn('"ready"', receiver.stderr.readline())
            status = self.sender("status", interrupted["id"])
            self.assertEqual((status["state"], status["next"]), ("partial", 2))
            self.assertIsNone(receiver.poll(), "a partial status leaves the receiver waiting for resume")
            final = self.sender("resume", path, interrupted["id"])
            out, err = receiver.communicate(timeout=60)
        self.assertEqual(receiver.returncode, 0, out + err)
        self.assertEqual((final["state"], final["parts"]), ("saved", [2, 3]))
        self.assertEqual(final["payload_bytes"], 16384)
        self.assertEqual((self.target / path.name).read_bytes(), path.read_bytes())

    def test_receiver_dies_after_publication_before_saved(self):
        self.prepare("lan")
        path = self.source / "stored.bin"
        path.write_bytes(bytes(range(256)) * 64)
        first = self.pair("send", path, "--single-attempt", die="saved", code=4)
        target = self.target / path.name
        before = target.stat()
        self.assertEqual(target.read_bytes(), path.read_bytes())
        final = self.pair("status", first["id"])
        self.assertEqual((final["state"], final["sha256"]), ("saved", first["sha256"]))
        self.assertEqual((target.stat().st_ino, target.stat().st_mtime_ns), (before.st_ino, before.st_mtime_ns))

    def test_one_way(self):
        self.prepare("lan")
        (self.source / "data.txt").write_bytes(b"x" * 500)
        (self.source / "other.bin").write_bytes(b"not selected")
        preview = self.pair("sync", self.source, "--select", "*.txt", "--dry-run")
        self.assertEqual(preview["files"][0]["state"], "new")
        self.assertEqual(preview["payload_bytes"], 0)
        self.assertEqual(list(self.target.iterdir()), [])
        sent = self.pair("sync", self.source, "--select", "*.txt", "--apply",
                         "--plan-sha256", preview["plan_sha256"])
        self.assertEqual(sent["plan_sha256"], preview["plan_sha256"])
        self.assertEqual(sent["payload_bytes"], 500)
        self.assertEqual((self.target / "data.txt").read_bytes(), b"x" * 500)
        self.assertFalse((self.target / "other.bin").exists())
        preview = self.pair("sync", self.source, "--select", "*.txt", "--dry-run")
        again = self.pair("sync", self.source, "--select", "*.txt", "--apply",
                          "--plan-sha256", preview["plan_sha256"])
        self.assertEqual(again["payload_bytes"], 0)
        self.assertEqual(again["files"][0]["state"], "unchanged")


if __name__ == "__main__":
    unittest.main()

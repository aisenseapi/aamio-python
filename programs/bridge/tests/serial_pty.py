"""Opt-in POSIX trial. Real bridge processes and pyserial, PTYs only, no external devices."""
import json
import os
from pathlib import Path
import pty
import select
import subprocess
import sys
import tempfile
import time
import unittest

from aamio import carry
from aamio.crypto import Keys, b64url, unb64url


class SerialTrial(unittest.TestCase):
    def setUp(self):
        self.left, self.right = Keys.generate(), Keys.generate()
        self.masters = set()
        self.addCleanup(self.close_ports)
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)

    def close_ports(self):
        for fd in self.masters:
            os.close(fd)

    def pair(self):
        master, slave = pty.openpty()
        self.masters.add(master)
        path = os.ttyname(slave)
        os.close(slave)
        return master, path

    def run_bridge(self, left, right):
        args = [sys.executable, "-B", "-m", "aamio_bridge", "link", "run", "--monitor",
                "--left-layout", "255,8,1500,1000", "--right-layout", "64,8,440,1000",
                "--left-port", left, "--right-port", right, "--left-key", self.left.public,
                "--right-key", self.right.public, "--expires", str(int(time.time()) + 60)]
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, bufsize=0)
        self.addCleanup(self.reap, proc)
        return proc

    def reap(self, proc):
        if proc.poll() is None:
            proc.terminate()
        if not proc.stdout.closed:
            proc.communicate(timeout=5)

    def read_line(self, fd, timeout=5):
        data = bytearray()
        end = time.monotonic() + timeout
        while len(data) < 2048:
            self.assertTrue(select.select([fd], [], [], max(0, end - time.monotonic()))[0],
                            "no line from PTY or bridge")
            part = os.read(fd, 1)
            self.assertTrue(part, "unexpected EOF")
            if part == b"\n":
                return bytes(data)
            data.extend(part)
        self.fail("oversized line")

    def tx(self, master):
        command, token, frame = self.read_line(master).split()
        self.assertEqual(command, b"TXID")
        return token, unb64url(frame.decode("ascii"))

    def answer(self, master, token):
        os.write(master, b"TXOKID " + token + b"\n")

    def send(self, master, envelope):
        wire = b"".join(b"RX " + b64url(f).encode("ascii") + b"\n" for f in carry.split(envelope, 255))
        os.write(master, wire[:7])
        os.write(master, wire[7:])

    def break_port(self, proc, master, handed, unknown):
        self.masters.remove(master)
        os.close(master)
        stdout, stderr = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 2, stderr)
        self.assertIn(json.loads(stderr)["error"], ("SerialException", "OSError"))
        end = json.loads(stdout.splitlines()[-1])
        self.assertEqual((end["state"], end["queued"], end["handed_over"], end["tx_unknown"]),
                         ("stopped", 0, handed, unknown))

    def test_two_names_for_one_terminal_are_refused(self):
        _, name = self.pair()
        alias = self.work / "alias"
        alias.symlink_to(name)
        proc = self.run_bridge(name, str(alias))
        stdout, stderr = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(json.loads(stderr)["error"], "two_distinct_local_ports_required")
        self.assertEqual(json.loads(stdout)["state"], "stopped")

    def test_timeout_hangup_reopen_and_complete(self):
        left, a = self.pair()
        right, b = self.pair()
        proc = self.run_bridge(a, b)
        self.assertEqual(json.loads(self.read_line(proc.stdout.fileno()))["state"], "up")
        raw = carry.write(self.left, self.right.public_raw, carry.SEALED, carry.MESSAGE, 0,
                          b"abcdefgh", 1, 100, bytes(293))
        self.send(left, raw)
        late, _ = self.tx(right)
        # Use the real default 12-second modem deadline and the 10-second monitor cadence.
        limit = time.monotonic() + 12.4
        pending = json.loads(self.read_line(proc.stdout.fileno(), 15))
        self.assertEqual((pending["state"], pending["queued"], pending["handed_over"]), ("up", 1, 0))
        time.sleep(max(0, limit - time.monotonic()))
        self.send(left, raw)
        abandoned, _ = self.tx(right)
        self.assertNotEqual(late, abandoned)
        self.answer(right, late)
        self.assertFalse(select.select([right], [], [], 0.2)[0], "late answer advanced another packet")
        self.break_port(proc, left, 0, 2)

        # New left terminal after a break. Reopen the surviving right port in a new process.
        left, a = self.pair()
        proc = self.run_bridge(a, b)
        self.assertEqual(json.loads(self.read_line(proc.stdout.fileno()))["state"], "up")
        self.send(left, raw)
        current, frame = self.tx(right)
        self.assertNotEqual(current, abandoned)
        self.answer(right, abandoned)
        self.assertFalse(select.select([right], [], [], 0.2)[0], "old answer survived reopen")
        self.answer(right, current)
        frames = [frame]
        for _ in range(7):
            token, frame = self.tx(right)
            frames.append(frame)
            self.answer(right, token)
        self.assertEqual(carry.reassemble(frames), raw)
        carry.read(raw, self.right, [self.left.public_raw])
        # Wait for the bridge to process the last TXOKID before the next link break.
        self.send(left, carry.write(self.left, self.right.public_raw, carry.SEALED, carry.MESSAGE, 0,
                                    b"abcdefgh", 2, 100, b"x"))
        self.tx(right)
        self.break_port(proc, right, 1, 1)


if __name__ == "__main__":
    unittest.main()

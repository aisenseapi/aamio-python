"""Optional, offline interoperability matrix. Explicit paths only. See README for invocation."""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from zipfile import ZipFile

import test_v2_live


WHEELS = {
    "aamio-0.7.12rc1-py3-none-any.whl": "6da088fb0087de65649ded15473897eae32cffc0a24c949f3e1726ab4516ef8a",
    "aamio_files-0.5.0a2-py3-none-any.whl": "44962b1d4b76f3d622a9be41700d1de3232e2b18e055bc0eeef4d8eaba46dc58",
}


class Mixed(unittest.TestCase):
    core = test_v2_live.Live.core
    pair = test_v2_live.Live.pair
    sender = test_v2_live.Live.sender

    def prepare(self, medium):
        test_v2_live.Live.prepare(self, medium)
        self.env[self.a if self.old_sends else self.b]["PYTHONPATH"] = self.legacy
        for home, expected in ((self.a, self.old_version if self.old_sends else self.current),
                               (self.b, self.current if self.old_sends else self.old_version)):
            probe = subprocess.run([sys.executable, "-B", "-c",
                                    "import aamio, aamio_files; print(aamio.__version__, aamio_files.__version__)"],
                                   env=self.env[home], capture_output=True, text=True, timeout=20, check=True)
            self.assertEqual(probe.stdout.strip(), expected)

    current = "0.7.25 0.5.2"

    def format_two(self, old_sends):
        self.old_sends, self.old_version, self.legacy = old_sends, "0.7.12rc1 0.5.0a2", self.old_pair
        # An older sender still closes the receiver with its pause.
        test_v2_live.Live.resume(self, "lan", pause_closes=old_sends)

    def format_one(self, old_sends):
        self.old_sends, self.old_version, self.legacy = old_sends, "0.7.15 0.4.4", self.stable
        self.prepare("lan")
        source = self.source / "sample.bin"
        source.write_bytes(bytes(range(256)) * 64)
        cmd = [sys.executable, "-B", "-u", "-m", "aamio_files", "--timeout", "25"]
        recv = subprocess.Popen([*cmd, "--home", self.b, "receive", "peer", self.target,
                                 "--accept-if", "name=sample.bin,max-bytes=16384"],
                                env=self.env[self.b], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, encoding="utf8")
        try:
            # The editions before 0.5.1 said it in Norwegian.
            self.assertRegex(recv.stdout.readline(), "^(Waiting|Venter) ")
            sent = subprocess.run([*cmd, "--home", self.a, "send", "peer", source],
                                  env=self.env[self.a], capture_output=True, timeout=90, encoding="utf8")
            self.assertEqual(sent.returncode, 0, sent.stdout + sent.stderr)
            out, err = recv.communicate(timeout=60)
            self.assertEqual(recv.returncode, 0, out + err)
            self.assertEqual((self.target / source.name).read_bytes(), source.read_bytes())
        finally:
            if recv.poll() is None:
                recv.kill()
            recv.communicate(timeout=10)

    def test_legacy_sends_v1(self):
        self.format_one(True)

    def test_candidate_sends_v1(self):
        self.format_one(False)

    def test_legacy_sends_v2(self):
        self.format_two(True)

    def test_candidate_sends_v2(self):
        self.format_two(False)

    def test_stable_core_refuses_single_attempt_before_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "unused"
            env = dict(os.environ, PYTHONPATH=self.stable_core, AAMIO_HOST="http://127.0.0.1:9",
                       AAMIO_BOARD="http://127.0.0.1:9", PYTHONUTF8="1")
            command = [sys.executable, "-B", "-m", "aamio_files", "--home", home]
            for args in (["send", "peer", "sample.bin", "--v2"], ["resume", "peer", "sample.bin", "a" * 32],
                         ["sync", "peer", "source", "--select", "*.bin"]):
                p = subprocess.run([*command, *args, "--single-attempt"], env=env, capture_output=True,
                                   encoding="utf8", timeout=15)
                self.assertEqual(p.returncode, 2)
                self.assertIn("local_send_until", p.stderr)
                self.assertFalse(home.exists())


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: check_compat.py BUNDLE_DIRECTORY AAMIO_PYTHON_0.7.15_CHECKOUT")
    bundle, stable = (Path(arg).resolve(strict=True) for arg in sys.argv[1:])
    Mixed.stable_core = str(stable / "src")
    Mixed.stable = os.pathsep.join((Mixed.stable_core, str(stable / "addons/files/python/src")))
    with tempfile.TemporaryDirectory() as folder:
        for filename, expected in WHEELS.items():
            wheel = bundle / filename
            if hashlib.sha256(wheel.read_bytes()).hexdigest() != expected:
                raise SystemExit("unexpected digest: " + filename)
            with ZipFile(wheel) as archive:
                for member in archive.namelist():
                    if member.startswith(("aamio/", "aamio_files/")):
                        archive.extract(member, folder)
        Mixed.old_pair = folder
        unittest.main(argv=sys.argv[:1], verbosity=2)

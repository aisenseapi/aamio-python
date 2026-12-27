"""The format against tests/sign_vectors.json, the file every client that takes it up is tested against."""

import base64
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from aamio.crypto import b64url, unb64url
from nacl.signing import SigningKey, VerifyKey

from aamio_sign import operations, signatures, web
from aamio_sign.errors import Refused


TESTS = Path(__file__).resolve().parents[3] / "tests"
FILE = TESTS / "sign_vectors.json"


@unittest.skipUnless(FILE.is_file(), "the shared vectors are part of the core test suite")
class VectorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.vectors = json.loads(FILE.read_text(encoding="utf-8"))

    def test_every_check_gives_the_shared_answer(self):
        kid = self.vectors["publishers"][1]["kid"]
        self.assertGreater(len(self.vectors["checks"]), 100)
        for row in self.vectors["checks"]:
            with self.subTest(row["case"]):
                raw = base64.b64decode(row["keys_b64"]) if "keys_b64" in row else row["keys"].encode("utf-8")
                raw += b" " * (row.get("keys_padded_to", len(raw)) - len(raw))
                try:
                    said = signatures.verify(row["token"], row["record"], signatures.load_jwks(raw), row.get("kid"))
                    self.assertEqual(("verified", kid), (row["status"], said))
                except Refused as refused:
                    self.assertEqual((refused.status, refused.reason), (row["status"], row.get("reason")))
                    self.assertTrue(str(refused) and refused.fix)

    def test_keys_signatures_and_key_files_have_the_shared_bytes(self):
        for row in self.vectors["publishers"]:
            key = SigningKey(bytes.fromhex(row["seed"])).verify_key
            self.assertEqual((b64url(bytes(key)), signatures.thumbprint(key)), (row["key"], row["kid"]), row["case"])
        for row in self.vectors["signed"]:
            private = SigningKey(bytes.fromhex(row["seed"]))
            self.assertEqual(signatures.sign(private, row["record"]), row["token"], row["case"])
            signatures.verify(row["token"], row["record"], signatures.jwks(private.verify_key))
        for row in self.vectors["key_files"]:
            made = signatures.key_file(*(VerifyKey(unb64url(key)) for key in row["keys"]))
            self.assertEqual(made.decode("ascii"), row["text"], row["case"])
            self.assertEqual(len(signatures.load_jwks(made)["keys"]), len(row["keys"]))
        self.assertEqual(operations.KEY_PATH, self.vectors["path"])

    def test_names_and_addresses(self):
        record = self.vectors["signed"][0]["record"]
        for name in self.vectors["names"]["valid"]:
            signatures.validate_record(dict(record, name=name))
        for name in self.vectors["names"]["invalid"]:
            with self.subTest(name=name[:40]), self.assertRaises(Refused):
                signatures.validate_record(dict(record, name=name))
        for url in self.vectors["urls"]["valid"]:
            web.validate_url(url)
        for url in self.vectors["urls"]["invalid"]:
            with self.subTest(url=url[:60]), self.assertRaises(Refused):
                web.validate_url(url)

    def test_the_longest_name_and_address_fit_in_a_signature(self):
        private = signatures.generate_key()
        keys = signatures.jwks(private.verify_key)
        longest = dict(self.vectors["signed"][0]["record"], size=signatures.MAX_INTEGER)
        page = {"kind": "url", "url": self.vectors["urls"]["valid"][-1], "size": longest["size"], "sha256": longest["sha256"]}
        self.assertEqual(len(page["url"]), web.MAX_URL)
        for record in (dict(longest, name="\u00e5" * 512), dict(longest, name="\U0001f44b" * 256), page):
            token = signatures.sign(private, record)
            self.assertLess(len(token), signatures.MAX_JWS)
            signatures.verify(token, record, keys)

    def test_the_file_is_the_one_the_generator_makes(self):
        with tempfile.TemporaryDirectory() as folder:
            made = Path(folder) / "sign_vectors.json"
            done = subprocess.run([sys.executable, "-B", str(TESTS / "make_sign_vectors.py"), str(made)], capture_output=True, timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(made.read_bytes(), FILE.read_bytes().replace(b"\r\n", b"\n"))


if __name__ == "__main__":
    unittest.main()

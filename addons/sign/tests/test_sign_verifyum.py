"""Exercise Verifyum with an in-memory HTTPS stand-in, never a public transaction."""

import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from aamio.crypto import b64url
from nacl.signing import SigningKey

from aamio_sign import operations, verifyum


FILE = b"example.jws"
DIGEST = hashlib.sha256(FILE).hexdigest()
PROOF_ID = "01" + "a" * 24
COMMITMENT = "sha256:c3620ca29356fb15d9984cf5cd72717671602d15108e594d42d139342a851681"
API = "https://api.verifyum.com/v2"
PROOF = f"https://{PROOF_ID}.verifyum.com/"
KEYS = "https://verifyum.com/.well-known/verifyum-service-keys.json"


class VerifyumTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "private.verifyum.json"
        self.calls = []
        self.reply = {"status": "queued", "proof_id": PROOF_ID, "network": "mainnet-beta",
                      "proof_url": "http://bad.invalid/", "status_url": "https://bad.invalid/"}
        self.key = SigningKey.generate()
        self.registry = {"keys": [{"algorithm": "ed25519", "status": "active", "network": "mainnet-beta",
                                   "key_id": "test", "public_key": b64url(bytes(self.key.verify_key))}]}
        self.metadata = {
            "schema": "https://verifyum.com/schema/proof-v2.json", "protocol": "verifyum", "version": 2,
            "proof_id": PROOF_ID, "commitment": COMMITMENT, "submitted_at": "2026-01-01T00:00:00Z",
            "anchor": {
                "provider": "solana", "network": "mainnet-beta", "status": "finalized", "slot": 123,
                "transaction_signature": "a" * 88, "anchor_address": "b" * 44, "block_time": None,
                "memo": f"verifyum:v2:id={PROOF_ID};alg=sha256;commitment={COMMITMENT[7:]}",
            },
        }
        self.sign_metadata()
        opener = patch.object(verifyum, "no_redirect_opener")
        self.open = opener.start().return_value.open
        self.addCleanup(opener.stop)
        self.open.side_effect = self.respond
        nonce = patch.object(verifyum.secrets, "token_bytes", return_value=bytes(32))
        self.nonce = nonce.start()
        self.addCleanup(nonce.stop)

    def sign_metadata(self):
        self.metadata.pop("service_signature", None)
        data = json.dumps(self.metadata, sort_keys=True, separators=(",", ":")).encode()
        self.metadata["service_signature"] = {
            "algorithm": "ed25519", "key_id": "test", "value": b64url(self.key.sign(data).signature),
        }

    def respond(self, request, timeout):
        self.assertGreater(timeout, 0)
        self.assertLessEqual(timeout, 15)
        self.calls.append((request.get_method(), request.full_url, request.data))
        response = {
            API + "/anchor": self.reply,
            API + "/proofs/" + PROOF_ID: self.reply,
            PROOF + ".well-known/verifyum.json": self.metadata,
            KEYS: self.registry,
        }[request.full_url]
        stream = io.BytesIO(json.dumps(response).encode())
        stream.status = 202 if request.data and self.reply["status"] in ("queued", "submitted") else 200
        return stream

    def anchor(self):
        return verifyum.anchor(DIGEST, len(FILE), self.path)

    def check(self):
        return verifyum.check(DIGEST, len(FILE), self.path)

    def test_exact_commitment_sends_only_public_fields_and_uses_fixed_hosts(self):
        self.assertEqual(self.anchor(), {"status": "pending", "proof_id": PROOF_ID, "proof_url": PROOF})
        self.nonce.assert_called_once_with(32)
        receipt = json.loads(self.path.read_bytes())
        self.assertEqual(receipt["private_draft"]["manifest"]["nonce"], "A" * 43)
        self.assertEqual(receipt["commitment"], COMMITMENT)
        self.assertEqual(receipt["proof_id"], PROOF_ID)
        self.assertEqual(receipt["version"], 3)
        self.assertEqual(receipt["proof_url"], PROOF)
        self.assertEqual(receipt["status"], "queued")
        if os.name == "posix":
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        [(method, url, data)] = self.calls
        self.assertEqual((method, url), ("POST", API + "/anchor"))
        self.assertEqual(json.loads(data), {
            "commitment": COMMITMENT,
            "idempotency_key": "py-" + hashlib.sha256(COMMITMENT.encode()).hexdigest()[:32],
        })
        self.reply["status"] = "finalized"
        self.assertEqual(self.check(), {"status": "finalized", "proof_id": PROOF_ID, "proof_url": PROOF})
        self.assertEqual(self.calls[1:], [
            ("GET", API + "/proofs/" + PROOF_ID, None),
            ("GET", PROOF + ".well-known/verifyum.json", None),
            ("GET", KEYS, None),
        ])
        self.registry["keys"][0]["status"] = "retired"
        self.assertEqual(self.anchor()["status"], "finalized")
        self.assertEqual(sum(method == "POST" for method, _, _ in self.calls), 1)

    def test_sign_then_verify_the_jws_with_a_finalized_proof(self):
        root = self.path.parent
        source = root / "package.zip"
        source.write_bytes(b"exact archive bytes")
        public = str(root / "publisher.jwks")
        operations.export(root, public, create=True)
        result, code = operations.create(root, str(source), verifyum=str(self.path))
        self.assertEqual((code, result["status"]), (4, "proof_pending"))
        receipt = json.loads(self.path.read_bytes())
        digest = hashlib.sha256(Path(result["signature"]).read_bytes()).hexdigest()
        self.assertEqual(receipt["private_draft"]["manifest"]["file"]["hash"]["value"], digest)
        self.reply["status"] = "finalized"
        self.metadata["commitment"] = receipt["commitment"]
        self.metadata["anchor"]["memo"] = self.metadata["anchor"]["memo"].replace(COMMITMENT[7:], receipt["commitment"][7:])
        self.sign_metadata()
        before = self.path.read_bytes()
        report = root / "report.html"
        answer, code = operations.verify(str(source), public=public, verifyum=str(self.path), report=str(report))
        self.assertEqual((code, answer["status"], answer["verifyum"]["status"]), (0, "verified", "finalized"))
        self.assertEqual(self.path.read_bytes(), before)
        html = report.read_text(encoding="utf-8")
        self.assertIn(PROOF, html)
        self.assertNotIn(receipt["private_draft"]["manifest"]["nonce"], html)
        self.assertEqual([method for method, _, _ in self.calls], ["POST", "GET", "GET", "GET"])

    def test_durable_draft_and_same_key_after_lost_response(self):
        def lost(request, timeout):
            self.assertIsNone(json.loads(self.path.read_bytes())["proof_id"])
            raise TimeoutError()

        self.open.side_effect = lost
        self.assertEqual(self.anchor(), {"status": "unavailable"})
        original = self.open.call_args.args[0].data
        self.assertEqual(self.check(), {"status": "pending"})
        self.open.assert_called_once()
        self.open.side_effect = self.respond
        self.assertEqual(self.anchor()["status"], "pending")
        self.assertEqual(self.calls[0][2], original)
        self.nonce.assert_called_once()
        self.reply["status"] = "failed"
        self.assertEqual(self.anchor()["status"], "failed")
        self.assertEqual(self.calls[-1][0], "GET")

    def test_write_failure_preserves_retryable_receipt(self):
        with patch.object(verifyum.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.anchor()
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.assertIsNone(json.loads(self.path.read_bytes())["proof_id"])
        self.assertEqual(self.anchor()["status"], "pending")
        self.assertEqual(self.calls[0], self.calls[1])

    def test_wrong_file_and_tampered_receipt_never_contact_verifyum(self):
        self.anchor()
        data = self.path.read_bytes()
        self.assertEqual(verifyum.anchor("0" * 64, len(FILE), self.path), {"status": "mismatch"})
        self.assertEqual(verifyum.check(DIGEST, 0, self.path), {"status": "mismatch"})
        self.assertEqual(data, self.path.read_bytes())
        self.path.write_bytes(data.replace(COMMITMENT.encode(), b"sha256:" + b"0" * 64))
        self.assertEqual(self.check(), {"status": "mismatch"})
        self.path.write_bytes(data.replace(PROOF_ID.encode(), b"bad.invalid/path"))
        with self.assertRaises(ValueError):
            self.check()
        self.open.assert_called_once()

    def test_missing_and_invalid_private_input_does_not_write_or_send(self):
        with self.assertRaises(FileNotFoundError):
            self.check()
        for digest, size in [(DIGEST.upper(), 1), ("x", 10), (DIGEST, True), (DIGEST, -1)]:
            with self.assertRaises(ValueError):
                verifyum.anchor(digest, size, self.path)
        self.assertFalse(self.path.exists())
        for data in (b"{}", b"[]", b"null", b'{"x":1,"x":2}', b" " * (verifyum._LIMIT + 1)):
            self.path.write_bytes(data)
            with self.assertRaises(ValueError):
                self.anchor()
            self.assertEqual(self.path.read_bytes(), data)
        self.open.assert_not_called()

    def test_only_signed_matching_metadata_counts(self):
        self.reply["status"] = "finalized"
        self.assertEqual(self.anchor()["status"], "finalized")
        for target, name, value in [
            (self.metadata, "proof_id", "0" * 26),
            (self.metadata, "commitment", "sha256:" + "0" * 64),
            (self.metadata["anchor"], "memo", "wrong"),
            (self.metadata["anchor"], "network", "devnet"),
            (self.metadata["anchor"], "status", "queued"),
            (self.metadata["anchor"], "block_time", "2026-02-30T01:23:45Z"),
        ]:
            with self.subTest(name=name), patch.dict(target, {name: value}):
                self.sign_metadata()
                self.assertEqual(self.check(), {"status": "mismatch"})
        self.sign_metadata()
        self.metadata["anchor"]["slot"] += 1
        self.assertEqual(self.check(), {"status": "mismatch"})
        self.sign_metadata()
        self.registry["keys"][0]["status"] = "revoked"
        self.assertEqual(self.check(), {"status": "mismatch"})
        self.registry["keys"][0]["status"] = "active"
        self.registry["keys"] *= 2
        self.assertEqual(self.check(), {"status": "mismatch"})

    def test_only_signed_block_time_returned_after_finalization(self):
        self.reply.update(status="submitted", block_time="ignored")
        self.assertEqual(self.anchor(), {"status": "pending", "proof_id": PROOF_ID, "proof_url": PROOF})
        self.reply["status"] = "finalized"
        self.metadata["anchor"]["block_time"] = "2026-01-01T00:00:03Z"
        self.sign_metadata()
        self.assertEqual(self.check(), {"status": "finalized", "proof_id": PROOF_ID, "proof_url": PROOF,
                                        "block_time": "2026-01-01T00:00:03Z"})
        self.metadata["anchor"]["block_time"] = "2026-01-01T00:00:04Z"
        self.assertEqual(self.check(), {"status": "mismatch"})

    def test_unsafe_id_redirect_truncated_and_oversized_json(self):
        self.reply["proof_id"] = "bad.invalid/path"
        self.assertEqual(self.anchor()["status"], "unavailable")
        self.assertIsNone(json.loads(self.path.read_bytes())["proof_id"])
        self.open.side_effect = HTTPError(API, 302, "Found", {"Location": "http://bad.invalid/"}, None)
        self.assertEqual(self.anchor()["status"], "unavailable")
        self.open.side_effect = None
        for data in [b"{", b'{"status":"ok","status":"ok"}', b" " * (verifyum._LIMIT + 1) + b"{}"]:
            self.open.return_value = io.BytesIO(data)
            self.open.return_value.status = 200
            self.assertEqual(self.anchor()["status"], "unavailable")
        self.assertEqual(self.open.call_count, 5)


if __name__ == "__main__":
    unittest.main()

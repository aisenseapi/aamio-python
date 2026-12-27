"""Signing, checking and opt-in anchoring at the contract 2 boundary."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from aamio.crypto import b64url, unb64url
from aamio_sign import operations, process, signatures, verifyum, web


class SignTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.source = self.root / "notes.txt"
        self.source.write_bytes("Håkon\n".encode())
        self.token = self.root / "notes.txt.jws"
        self.public = self.root / "signing.jwks"
        self.receipt = self.root / "private.json"
        self.directory = self.root / "home"
        self.directory.mkdir()
        self.input = {"file": str(self.source)}
        self.output = {"target": str(self.source), "public": str(self.public)}
        self.web = self.mock(web, "fetch")
        self.web.side_effect = AssertionError("unexpected network access")
        self.service = self.mock(verifyum, "_request")
        self.service.side_effect = AssertionError("unexpected Verifyum request")
        self.kid = self.run_addon("keygen", out=str(self.public))["kid"]

    def mock(self, module, name):
        change = patch.object(module, name)
        self.addCleanup(change.stop)
        return change.start()

    def run_addon(self, action, code=0, kind="command", **args):
        reply = process.handle({"aamio_addon": 2, "kind": kind, "name": action,
                                "state_dir": str(self.directory), "arguments": args})
        self.assertEqual(reply["exit_code"], code, reply)
        self.assertEqual(reply["is_error"], code != 0)
        result = reply["result"]
        if code:
            # Whatever goes wrong, a program gets a reason and a person a fix.
            self.assertRegex(result["reason"], r"^[a-z_]+$")
            self.assertRegex(result["fix"], r"^[A-Z].*[^ ]$")
            self.assertRegex(result["status"], r"^[a-z_]+$")
        return result

    def test_publish_without_private_key_or_replacement(self):
        seed = self.directory / "publisher.ed25519"
        first = seed.read_bytes()
        if os.name == "posix":
            self.assertEqual(seed.stat().st_mode & 0o777, 0o600)
        public = self.public.read_text()
        self.assertNotIn(b64url(first), public)
        self.assertNotIn('"d"', public)
        second = self.root / "another.jwks"
        self.run_addon("keygen", 2, out=str(second))
        self.assertFalse(second.exists())
        self.assertEqual(first, seed.read_bytes())
        self.run_addon("public", out=str(second))
        self.assertEqual(second.read_text(), public)
        self.run_addon("create", 2, file=str(seed))
        self.run_addon("create", 2, **self.input, signature=str(self.source))
        self.assertEqual(self.source.read_bytes(), "Håkon\n".encode())

    def test_sign_and_verify_any_file_offline(self):
        for data in (b"", b"\x00\xffZIP\n" * 300000, "Tekst 😊".encode()):
            with self.subTest(size=len(data)):
                self.source.write_bytes(data)
                made = self.run_addon("create", **self.input)
                self.assertEqual(made["record"]["size"], len(data))
                self.assertEqual(made["record"]["sha256"], hashlib.sha256(data).hexdigest())
                checked = self.run_addon("verify", **self.output, kid=self.kid)
                self.assertTrue(checked["signature_verified"])
                self.assertEqual(checked["kid"], self.kid)
                self.assertNotIn("verifyum", checked)
                self.token.unlink()

    def test_wrong_content_key_pin_or_name(self):
        self.run_addon("create", **self.input)
        self.run_addon("verify", 2, target=str(self.source))
        self.run_addon("verify", 2, **self.output, domain="example.org")
        self.run_addon("verify", 3, **self.output, kid="A" * 43)
        copy = self.root / "renamed.txt"
        copy.write_bytes(self.source.read_bytes())
        self.run_addon("verify", 3, public=str(self.public), target=str(copy), signature=str(self.token))
        self.source.write_bytes(self.source.read_bytes().upper())
        self.run_addon("verify", 3, **self.output)
        original = self.token.read_bytes()
        self.run_addon("create", 2, **self.input)
        self.assertEqual(self.token.read_bytes(), original)
        self.source.write_bytes(copy.read_bytes())
        self.public.write_text(json.dumps(signatures.jwks(signatures.generate_key().verify_key)))
        self.run_addon("verify", 3, **self.output)

    def test_rotated_key_list_and_strict_jwks(self):
        self.run_addon("create", **self.input)
        key = json.loads(self.public.read_bytes())["keys"][0]
        other = signatures.jwks(signatures.generate_key().verify_key)["keys"][0]
        self.public.write_text(json.dumps({"keys": [other, key]}))
        self.run_addon("verify", **self.output)
        # Keys this check cannot use are passed over, as RFC 7517 says. The key itself has to be there and be allowed to verify.
        rsa = {"kty": "RSA", "n": "AQAB", "e": "AQAB", "kid": "web tokens"}
        for entries, code in (([rsa, key], 0), ([key, key], 0), ([dict(key, kid="2026")], 0), ([dict(key, alg="none")], 3),
                              ([dict(key, use="enc")], 3), ([dict(other, kid=key["kid"])], 3), ([rsa], 3), ([], 3)):
            self.public.write_text(json.dumps({"keys": entries, "updated": "2026-12-27"}))
            result = self.run_addon("verify", code, **self.output)
            self.assertEqual(result.get("reason"), "key_not_listed" if code else None)
        self.public.write_text(json.dumps({"keys": [dict(key, d="private")]}))
        self.assertEqual(self.run_addon("verify", 2, **self.output)["reason"], "private_key_published")
        self.public.write_text('{"keys":[],"keys":' + json.dumps([key]) + '}')
        self.assertEqual(self.run_addon("verify", 2, **self.output)["reason"], "invalid_key_list")

    def test_jws_requires_exact_profile_and_real_signature(self):
        record = self.run_addon("create", **self.input)["record"]
        header, body, sig = self.token.read_text().split(".")
        head = json.loads(unb64url(header))
        private = operations._load_private(self.directory)
        for raw in (json.dumps(dict(head, alg="none")), json.dumps(dict(head, jku="https://example.org")),
                    json.dumps(dict(head, typ="JWT")), '{"alg":"none",' + json.dumps(head)[1:]):
            message = b64url(raw.encode()) + "." + body
            self.token.write_text(message + "." + b64url(private.sign(message.encode()).signature))
            self.run_addon("verify", 2, **self.output)
        self.token.write_text(header + "." + body + "." + b64url(bytes(64)))
        self.run_addon("verify", 3, **self.output)
        for value in (header + "." + body + "." + sig + "=", "..", "x" * (signatures.MAX_JWS + 1)):
            self.token.write_text(value)
            self.run_addon("verify", 2, **self.output)
        for value in (True, 1.0, -1):
            with self.assertRaises(ValueError):
                signatures.sign(private, dict(record, size=value))

    def test_page_bound_to_url_and_bytes(self):
        url = "https://www.example.org/news?lang=no"
        self.run_addon("create", **self.input, url=url)
        self.run_addon("verify", **self.output, url=url)
        self.run_addon("verify", 3, **self.output, url=url + "x")
        self.run_addon("verify", 3, **self.output)
        self.run_addon("create", 2, **self.input, url="http://www.example.org/")
        self.web.assert_not_called()
        pages = {"https://example.org/.well-known/aamio-signing-keys.json": self.public.read_bytes(),
                 "https://www.example.org/news.jws?lang=no": self.token.read_bytes(),
                 url: self.source.read_bytes()}
        self.web.side_effect = lambda address, limit, seconds=5: pages[address]
        checked = self.run_addon("verify", target=url, domain="Example.org")
        self.assertEqual(checked["publisher"], {"domain": "example.org"})
        pages[url] += b" "
        self.run_addon("verify", 3, target=url, domain="example.org")

    def test_proof_covers_jws_and_is_required_when_requested(self):
        receipt = str(self.receipt)
        anchor = self.mock(verifyum, "anchor")
        check = self.mock(verifyum, "check")
        anchor.return_value = {"status": "pending"}
        result = self.run_addon("create", 4, **self.input, verifyum=receipt)
        self.assertTrue(result["signed"])
        token = self.token.read_bytes()
        args = (hashlib.sha256(token).hexdigest(), len(token), self.receipt)
        anchor.assert_called_once_with(*args)
        self.assertEqual(result["status"], "proof_pending")
        for state, code in (("pending", 4), ("unavailable", 5), ("failed", 2), ("mismatch", 3), ("finalized", 0)):
            check.return_value = {"status": state}
            result = self.run_addon("verify", code, **self.output, verifyum=receipt)
            self.assertTrue(result["signature_verified"])
            self.assertEqual(result["status"] == "verified", state == "finalized")
            check.assert_called_with(*args)
        check.side_effect = FileNotFoundError()
        result = self.run_addon("verify", 2, **self.output, verifyum=receipt)
        self.assertEqual(result["status"], "proof_receipt_error")
        check.reset_mock()
        self.source.write_bytes(b"changed")
        self.run_addon("verify", 3, **self.output, verifyum=receipt)
        check.assert_not_called()

    def test_mcp_accepts_only_supplied_data(self):
        record = self.run_addon("create", **self.input)["record"]
        args = dict(domain="example.org", name=self.source.name, signature=self.token.read_text())
        self.web.side_effect = lambda address, limit: self.public.read_bytes()
        tool = "aamio_addon_sign_verify"
        checked = self.run_addon(tool, kind="tool", **args, text=self.source.read_text(encoding="utf-8"))
        self.assertEqual(checked["checked"], "supplied_text")
        checked = self.run_addon(tool, kind="tool", **args, sha256=record["sha256"], size=record["size"])
        self.assertEqual(checked["checked"], "supplied_digest")
        self.run_addon(tool, 3, kind="tool", **args, text="different")
        self.web.reset_mock()
        self.run_addon(tool, 2, kind="tool", **args, text="", sha256=record["sha256"])
        self.run_addon(tool, 2, kind="tool", **args, text="", verifyum=str(self.receipt))
        self.run_addon("create", 2, kind="tool", **self.input)
        self.web.assert_not_called()

    def test_report_waits_for_proof_and_excludes_private_data(self):
        report = self.root / "checked.html"
        receipt = str(self.receipt)
        check = self.mock(verifyum, "check")
        self.run_addon("create", **self.input)
        check.return_value = {"status": "pending"}
        self.run_addon("verify", 4, **self.output, report=str(report), verifyum=receipt)
        self.assertFalse(report.exists())
        check.return_value = {"status": "finalized", "proof_url": "https://example.org/"}
        self.run_addon("verify", **self.output, report=str(report), verifyum=receipt)
        page = report.read_text(encoding="utf-8")
        self.assertIn("https://example.org/", page)
        self.assertIn(self.kid, page)
        self.assertNotIn(str(self.root), page)
        self.assertNotIn("private.json", page)
        self.assertNotIn(b64url((self.directory / "publisher.ed25519").read_bytes()), page)
        self.assertNotIn("Håkon", page)

    @unittest.skipUnless(shutil.which("node"), "needs Node.js with Web Crypto")
    def test_browser_check_uses_the_signed_bytes_and_name(self):
        report = self.root / "check.html"
        self.source.write_bytes(b"123")
        self.run_addon("create", **self.input)
        self.run_addon("verify", **self.output, report=str(report))
        self.assertIn('const token = "' + self.token.read_text() + '", x = "', report.read_text(encoding="utf-8"))
        script = report.read_text(encoding="utf-8").split("<script>")[1].split("</script>")[0]
        harness = """
const {webcrypto: crypto} = require("node:crypto");
const document = {getElementById: () => ({})};
"""
        assertions = """
const assert = require("node:assert/strict");
const file = (name,data) => ({name, size:data.length, arrayBuffer:async () => Buffer.from(data)});
(async () => {
  assert.equal(await check(file("notes.txt","123")), "ok");
  assert.equal(await check(file("other.txt","123")), "name");
  assert.equal(await check(file("notes.txt","321")), "content");
  assert.equal(await check(file("notes.txt","1234")), "content");
  assert.match(answers.name("other.txt"), /signed as notes\\.txt and your copy is called other\\.txt/);
  for (const found of ["ok", "name", "content", "signature"]) assert.match(answers[found]("x"), /^[A-Z].*\\.$/);
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
        result = subprocess.run([shutil.which("node"), "-"], text=True, input=harness + script + assertions,
                                encoding="utf-8", capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

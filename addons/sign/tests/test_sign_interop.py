"""Check both directions with Node's crypto module. Each private key stays in its own process."""

import hashlib
import json
import shutil
import subprocess
import unittest

from aamio_sign.signatures import generate_key, jwks, sign, verify


NODE = shutil.which("node")
RECORD = {"kind": "file", "sha256": hashlib.sha256(b"abc").hexdigest(), "size": 3, "name": "example.zip"}
SCRIPT = r"""
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const input = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const encode = obj => Buffer.from(JSON.stringify(obj)).toString("base64url");
const decode = part => JSON.parse(Buffer.from(part, "base64url").toString("utf8"));
function thumbprint({crv, kty, x}) {
    return crypto.createHash("sha256").update(JSON.stringify({crv, kty, x})).digest("base64url");
}
if (input.token) {
    const key = input.keys.keys[0];
    assert.equal(key.kty, "OKP");
    assert.equal(key.crv, "Ed25519");
    assert.equal(key.alg, "Ed25519");
    assert.equal(key.kid, thumbprint(key));
    assert.ok(!("d" in key));
    const parts = input.token.split(".");
    assert.equal(parts.length, 3);
    const [head, body, sig] = parts;
    assert.deepEqual(decode(head), {alg: "Ed25519", kid: key.kid, typ: "aamio-sign-v1+jws"});
    assert.deepEqual(decode(body), input.record);
    const publicKey = crypto.createPublicKey({key, format: "jwk"});
    assert.ok(crypto.verify(null, Buffer.from(head + "." + body), publicKey, Buffer.from(sig, "base64url")));
} else {
    const {publicKey, privateKey} = crypto.generateKeyPairSync("ed25519");
    const key = publicKey.export({format: "jwk"});
    Object.assign(key, {kid: thumbprint(key), alg: "Ed25519", use: "sig"});
    // Deliberately vary JSON key order. JWS covers the original encoded segments.
    const head = encode({typ: "aamio-sign-v1+jws", kid: key.kid, alg: key.alg});
    const {size, sha256, name, kind} = input.record;
    const data = head + "." + encode({size, sha256, name, kind});
    const signature = crypto.sign(null, Buffer.from(data), privateKey).toString("base64url");
    console.log(JSON.stringify({token: data + "." + signature, keys: {keys: [key]}}));
}
"""


@unittest.skipUnless(NODE, "needs Node.js")
class InteropTests(unittest.TestCase):
    def node(self, **values):
        result = subprocess.run([NODE, "-e", SCRIPT], input=json.dumps(dict(record=RECORD, **values)),
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_node_verifies_python(self):
        private = generate_key()
        self.node(token=sign(private, RECORD), keys=jwks(private.verify_key))

    def test_python_verifies_node(self):
        result = json.loads(self.node())
        keys = result["keys"]
        self.assertEqual(verify(result["token"], RECORD, keys), keys["keys"][0]["kid"])
        with self.assertRaises(ValueError):
            verify(result["token"], dict(RECORD, name="other.zip"), keys)


if __name__ == "__main__":
    unittest.main()

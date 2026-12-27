"""Optional Verifyum v2 timestamp for the exact bytes of a signed JWS.

The private receipt links the file to the public proof. Share it only with
someone who should be able to make that link. We check Verifyum's signed
metadata against its published registry, without independently querying Solana.
"""

import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
from datetime import datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

from aamio.client import no_redirect_opener
from aamio.crypto import b64url, unb64url
from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey


_API = "https://api.verifyum.com/v2"
_KEYS = "https://verifyum.com/.well-known/verifyum-service-keys.json"
_SCHEMA = "https://verifyum.com/schema/receipt-v1.json"
_LIMIT = 256 * 1024
_NETWORK = "mainnet-beta"


def _proof_id(value):
    return isinstance(value, str) and re.fullmatch(r"[0-7][0-9a-hjkmnp-tv-z]{25}", value) is not None


def _timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value):
        return False
    try:
        datetime.fromisoformat(value[:-1])
    except ValueError:
        return False
    return True


def _decode(value, length):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("Invalid Verifyum base64url")
    raw = unb64url(value)
    if len(raw) != length or b64url(raw) != value:
        raise ValueError("Invalid Verifyum base64url")
    return raw


def _json(value):
    # The v2 manifest and metadata use only ASCII field names, strings,
    # null and small integers. This subset has the same encoding as JCS.
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate Verifyum field")
    return result


def _invalid_number(value):
    raise ValueError("Invalid Verifyum number")


def _read(stream):
    data = stream.read(_LIMIT + 1)
    if len(data) > _LIMIT:
        raise ValueError("Verifyum document too large")
    try:
        document = json.loads(data.decode("utf-8"), object_pairs_hook=_object,
                              parse_float=_invalid_number, parse_constant=_invalid_number)
    except RecursionError:
        raise ValueError("Verifyum document nested too deeply") from None
    if not isinstance(document, dict):
        raise ValueError("Expected a Verifyum JSON object")
    return document


class _Unavailable(Exception):
    pass


def _request(url, payload=None):
    # Every URL is constructed here from fixed origins and validated proof IDs.
    # Neither the receipt nor a response can choose a host, path or redirect.
    headers = {"Accept": "application/json"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    request = Request(url, data=_json(payload) if payload is not None else None, headers=headers)
    try:
        with no_redirect_opener().open(request, timeout=10) as response:
            if response.status not in ((200, 202) if payload is not None else (200,)):
                raise _Unavailable()
            return _read(response)
    except HTTPError as exc:
        exc.close()
        raise _Unavailable() from None
    except (OSError, HTTPException, ValueError):
        raise _Unavailable() from None


def _manifest(digest, size, nonce):
    return {
        "file": {"hash": {"algorithm": "sha256", "value": digest}, "size": str(size)},
        "nonce": nonce, "protocol": "verifyum", "version": 2,
    }


def _commitment(manifest):
    return "sha256:" + hashlib.sha256(b"verifyum:commitment:v2\n" + _json(manifest)).hexdigest()


def _load(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Expected a regular Verifyum receipt")
    with path.open("rb") as stream:
        return _read(stream)


def _save(stream, receipt):
    stream.write(_json(receipt) + b"\n")
    stream.flush()
    os.fsync(stream.fileno())


def _create(path, digest, size):
    manifest = _manifest(digest, size, b64url(secrets.token_bytes(32)))
    commitment = _commitment(manifest)
    receipt = {
        # Receipt v3 carries a v2 commitment and no offline witness chain.
        "schema": _SCHEMA, "protocol": "verifyum", "version": 3,
        "proof_id": None, "commitment": commitment, "status": None, "proof_url": None,
        "private_draft": {
            "format": "verifyum-private-draft", "version": 2,
            "manifest": manifest, "commitment": commitment,
        },
    }
    # Save before POST so a lost response can never cost us the nonce.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            _save(stream, receipt)
    except OSError:
        # Nothing is sent yet, and half a receipt would stop the next try.
        path.unlink(missing_ok=True)
        raise
    return receipt


def _record_id(path, receipt, proof_id, state):
    # Keep the original retryable draft intact until the replacement is durable.
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            _save(stream, {**receipt, "proof_id": proof_id, "status": state,
                           "proof_url": f"https://{proof_id}.verifyum.com/"})
        if _load(path) != receipt:
            raise ValueError("Verifyum receipt changed while anchoring")
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _verified(metadata, proof_id, commitment):
    anchor = metadata.get("anchor")
    signature = metadata.get("service_signature")
    memo = f"verifyum:v2:id={proof_id};alg=sha256;commitment={commitment[7:]}"
    if not (
        set(metadata) == {"schema", "protocol", "version", "proof_id", "commitment", "submitted_at",
                          "anchor", "service_signature"}
        and metadata["schema"] == "https://verifyum.com/schema/proof-v2.json"
        and metadata["protocol"] == "verifyum" and metadata["version"] == 2
        and metadata["proof_id"] == proof_id and metadata["commitment"] == commitment
        and _timestamp(metadata["submitted_at"])
        and isinstance(anchor, dict) and set(anchor) == {"provider", "network", "transaction_signature",
                                                        "slot", "block_time", "anchor_address", "memo", "status"}
        and type(anchor["slot"]) is int and 0 <= anchor["slot"] < 2**53
        and (anchor["block_time"] is None or _timestamp(anchor["block_time"]))
        and isinstance(anchor["transaction_signature"], str)
        and re.fullmatch("[1-9A-HJ-NP-Za-km-z]{80,90}", anchor["transaction_signature"])
        and isinstance(anchor["anchor_address"], str)
        and re.fullmatch("[1-9A-HJ-NP-Za-km-z]{32,44}", anchor["anchor_address"])
        and anchor["status"] == "finalized"
        and anchor.get("network") == _NETWORK and anchor.get("provider") == "solana"
        and anchor.get("memo") == memo
        and isinstance(signature, dict) and set(signature) == {"algorithm", "key_id", "value"}
        and signature["algorithm"] == "ed25519" and isinstance(signature["key_id"], str)
        and re.fullmatch("[A-Za-z0-9._-]{1,64}", signature["key_id"])
    ):
        return False
    registry = _request(_KEYS)
    if not isinstance(registry.get("keys"), list):
        return False
    keys = [entry for entry in registry["keys"] if isinstance(entry, dict)
            and entry.get("key_id") == signature["key_id"] and entry.get("network") == _NETWORK
            and entry.get("algorithm") == "ed25519" and entry.get("status") in ("active", "retired")]
    if len(keys) != 1:
        return False
    try:
        key = VerifyKey(_decode(keys[0].get("public_key"), 32))
        signed = _json({k: v for k, v in metadata.items() if k != "service_signature"})
        key.verify(signed, _decode(signature.get("value"), 64))
    except (BadSignatureError, ValueError):
        return False
    return True


def _run(digest, size, path, create):
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest) or type(size) is not int or size < 0:
        raise ValueError("Expected a lowercase SHA-256 digest and a non-negative byte count")
    try:
        receipt = _load(path)
    except FileNotFoundError:
        if not create:
            raise
        receipt = _create(path, digest, size)
    draft = receipt.get("private_draft")
    proof_id = receipt.get("proof_id")
    if not (
        receipt.get("schema") == _SCHEMA and receipt.get("protocol") == "verifyum"
        and receipt.get("version") in (2, 3, 4) and "proof_id" in receipt
        and (proof_id is None or _proof_id(proof_id))
        and isinstance(draft, dict) and isinstance(draft.get("manifest"), dict)
    ):
        raise ValueError("Invalid Verifyum receipt")
    manifest = draft["manifest"]
    nonce = manifest.get("nonce")
    _decode(nonce, 32)
    if manifest != _manifest(digest, size, nonce):
        return {"status": "mismatch"}
    commitment = _commitment(manifest)
    if draft.get("commitment") != commitment or receipt.get("commitment") != commitment:
        return {"status": "mismatch"}
    info = {}
    try:
        if proof_id is None:
            if not create:
                return {"status": "pending"}
            # Same deterministic retry key as the Verifyum Python client.
            reply = _request(_API + "/anchor", {
                "commitment": commitment,
                "idempotency_key": "py-" + hashlib.sha256(commitment.encode()).hexdigest()[:32],
            })
            proof_id = reply.get("proof_id")
            if not _proof_id(proof_id):
                return {"status": "unavailable"}
        else:
            info = {"proof_id": proof_id}
            reply = _request(f"{_API}/proofs/{proof_id}")
        if (reply.get("proof_id") != proof_id or reply.get("network") != _NETWORK
                or reply.get("commitment", commitment) != commitment):
            return {"status": "mismatch"}
        state = reply.get("status")
        if state not in ("queued", "submitted", "failed", "finalized"):
            return {"status": "unavailable", **info}
        if receipt["proof_id"] is None:
            _record_id(path, receipt, proof_id, state)
        info = {"proof_id": proof_id, "proof_url": f"https://{proof_id}.verifyum.com/"}
        if state != "finalized":
            return {"status": "failed" if state == "failed" else "pending", **info}
        metadata = _request(info["proof_url"] + ".well-known/verifyum.json")
        if not _verified(metadata, proof_id, commitment):
            return {"status": "mismatch"}
        if metadata["anchor"]["block_time"] is not None:
            info["block_time"] = metadata["anchor"]["block_time"]
        return {"status": "finalized", **info}
    except _Unavailable:
        return {"status": "unavailable", **info}


def anchor(sha256: str, size: int, path: Path) -> dict:
    """Create or resume a private receipt. Only the commitment and retry key leave."""
    return _run(sha256, size, path, True)


def check(sha256: str, size: int, path: Path) -> dict:
    """Check a receipt read-only. No POST, even if the original request timed out."""
    return _run(sha256, size, path, False)

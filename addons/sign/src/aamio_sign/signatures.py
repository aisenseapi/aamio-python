"""A publisher's signature on a file or a web page. This module is the format. It opens no file and no connection.

The signature is a compact JWS (RFC 7515) of at most 16384 characters:

- The header is exactly typ aamio-sign-v1+jws, alg Ed25519 (RFC 9864) and kid,
  the RFC 7638 thumbprint of the signing key.
- The payload is exactly kind, size, sha256 and a name or a url. kind is file or
  url. size is the number of bytes. sha256 is in lowercase hexadecimal. name is
  the base name of the file in Unicode NFC, which gives the same name on a Mac
  and on Windows. url is the exact HTTPS address.
- The encoded segments are what is signed. Members come in any order, and line
  breaks after the last segment are allowed.

The publisher's keys are a JWK Set (RFC 7517) of at most 65536 bytes and 64
keys. A reader ignores members it does not know and passes over keys it cannot
use, so one list can also hold keys for other uses:

- A key counts when kty is OKP, crv is Ed25519 and x is 32 bytes in canonical
  base64url. use, alg and key_ops must allow it to verify where they are given.
- It is found by the thumbprint computed from x. The kid in the list is there
  for other readers.
- A list that also gives the private half of the key is refused.
- An empty list is valid. That is how a publisher withdraws every key.

All JSON here has unique member names, finite numbers, integers within 2**53 - 1
and at most 16 levels. The shared vectors are in tests/sign_vectors.json.
"""

import hashlib
import json
import math
import re

from nacl.exceptions import BadSignatureError
from nacl.signing import SigningKey, VerifyKey

from aamio.crypto import b64url, unb64url

from .errors import invalid, mismatch
from .web import validate_url


TYPE = "aamio-sign-v1+jws"
ALG = "Ed25519"  # RFC 9864
MAX_JWS = 16384
MAX_JWKS = 65536
MAX_KEYS = 64
MAX_DEPTH = 16
MAX_INTEGER = 2 ** 53 - 1


def _unique(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("a member name occurs twice")
        result[name] = value
    return result


def _integer(text):
    value = int(text)
    if abs(value) > MAX_INTEGER:
        raise ValueError("an integer is out of range")
    return value


def _float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("a number is not finite")
    return value


def _constant(_text):
    raise ValueError("a number is not finite")


def _depth(value, level=1):
    if isinstance(value, (dict, list)):
        if level > MAX_DEPTH:
            raise ValueError("it is nested too deeply")
        for child in value.values() if isinstance(value, dict) else value:
            _depth(child, level + 1)


def _object(raw):
    """A JSON object that every client reads the same way. ValueError says in a few words what is wrong."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("it is not UTF-8") from None
    try:
        data = json.loads(text, object_pairs_hook=_unique, parse_int=_integer, parse_float=_float, parse_constant=_constant)
        _depth(data)
    except (json.JSONDecodeError, RecursionError):
        raise ValueError("it is not JSON") from None
    if not isinstance(data, dict):
        raise ValueError("it is not a JSON object")
    return data


def _json(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":")).encode("ascii")


def _decode(value, length=None):
    """Canonical base64url without padding, and of one length where the format has one."""
    try:
        raw = unb64url(value) if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]+", value) else b""
    except ValueError:
        raw = b""
    if not raw or b64url(raw) != value or (length is not None and len(raw) != length):
        raise ValueError("a part is not base64url of the right length")
    return raw


def generate_key():
    return SigningKey.generate()


def thumbprint(key: VerifyKey) -> str:
    """The key fingerprint: RFC 7638 over crv, kty and x."""
    return b64url(hashlib.sha256(_json({"kty": "OKP", "crv": "Ed25519", "x": b64url(bytes(key))})).digest())


def jwks(*keys: VerifyKey) -> dict:
    """The key list to publish. It holds public keys only."""
    return {"keys": [{"kty": "OKP", "crv": "Ed25519", "x": b64url(bytes(key)), "kid": thumbprint(key),
                      "alg": ALG, "use": "sig"} for key in keys]}


def key_file(*keys: VerifyKey) -> bytes:
    """The bytes to publish. Every client writes the same file for the same keys."""
    return (json.dumps(jwks(*keys), indent=2) + "\n").encode("ascii")


def _bad_list(why):
    return invalid("invalid_key_list", f"The publisher's key list cannot be used: {why}",
                   "Get the key list again from the publisher. The file from aamio addon sign public can be published as it is.")


def load_jwks(raw: bytes) -> dict:
    if len(raw) > MAX_JWKS:
        raise _bad_list(f"it is larger than {MAX_JWKS} bytes")
    try:
        keys = _object(raw)
    except ValueError as exc:
        raise _bad_list(exc) from None
    _entries(keys)
    return keys


def _entries(keys):
    entries = keys.get("keys") if isinstance(keys, dict) else None
    if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise _bad_list("keys is not a list of keys")
    if len(entries) > MAX_KEYS:
        raise _bad_list(f"it has more than {MAX_KEYS} keys")
    return entries


def _listed(entry):
    """The Ed25519 key of an entry, or None for a key of another kind."""
    if entry.get("kty") != "OKP" or entry.get("crv") != "Ed25519":
        return None
    try:
        return VerifyKey(_decode(entry.get("x"), 32))
    except ValueError:
        return None


def _may_verify(entry):
    if entry.get("use", "sig") != "sig" or entry.get("alg", ALG) not in (ALG, "EdDSA"):
        return False
    uses = entry.get("key_ops", ["verify"])
    return isinstance(uses, list) and "verify" in uses


def find_key(keys: dict, kid: str) -> VerifyKey:
    """The listed key with this thumbprint."""
    found = None
    for entry in _entries(keys):
        key = _listed(entry)
        if key is None or thumbprint(key) != kid:
            continue
        if "d" in entry:
            raise invalid("private_key_published",
                          "The key list gives away the private half of the signing key, so anyone could have made this signature",
                          "Do not trust this signature. The publisher has to make a new key and publish only the public key list.")
        if _may_verify(entry):
            found = key
    if found is None:
        raise mismatch("key_not_listed", "The key that made this signature is not on the publisher's list",
                       "Do not use this copy until you know why. If the publisher has changed keys, get the new key list from them.", kid=kid)
    return found


def _check(record):
    """ValueError when this is no record. The size is an integer to Python and not a bool, and to the format as well."""
    if not isinstance(record, dict) or record.get("kind") not in ("file", "url"):
        raise ValueError("it is neither a file nor a web page")
    field = "url" if record["kind"] == "url" else "name"
    if set(record) != {"kind", field, "size", "sha256"}:
        raise ValueError(f"it must have kind, {field}, size and sha256 and nothing else")
    if type(record["size"]) is not int or not 0 <= record["size"] <= MAX_INTEGER:
        raise ValueError("the size is not a number of bytes")
    if not isinstance(record["sha256"], str) or not re.fullmatch("[0-9a-f]{64}", record["sha256"]):
        raise ValueError("the SHA-256 is not 64 lowercase hexadecimal characters")
    if field == "url":
        validate_url(record["url"])
        return
    name = record["name"]
    try:
        size = len(name.encode("utf-8")) if isinstance(name, str) else 0
    except UnicodeEncodeError:
        size = 0
    if not 1 <= size <= 1024 or name in (".", "..") or re.search(r"[/\\\x00-\x1f\x7f]", name):
        raise ValueError("the name is not a plain file name")


def validate_record(record):
    try:
        _check(record)
    except ValueError as exc:
        raise invalid("invalid_record", f"This cannot be signed or checked: {exc}",
                      "Give a plain file name or a public HTTPS address, the size in bytes and the SHA-256 in lowercase hexadecimal.") from None


def sign(private: SigningKey, record: dict) -> str:
    validate_record(record)
    header = {"typ": TYPE, "alg": ALG, "kid": thumbprint(private.verify_key)}
    message = b64url(_json(header)) + "." + b64url(_json(record))
    return message + "." + b64url(private.sign(message.encode("ascii")).signature)


def _bad_token(why):
    return invalid("invalid_signature_file", f"This is not a signature from aamio sign: {why}",
                   "Give the whole line in the .jws file, character for character. If you did, get the .jws again from the publisher.")


def _compare(signed, record):
    """The signed record against what is here. The content and the name are told apart, since only one of them is damage."""
    if signed == record:
        return
    same_content = (signed["size"], signed["sha256"]) == (record["size"], record["sha256"])
    was, here = signed.get("name") or signed["url"], record.get("name") or record["url"]
    facts = {"signed": signed, "content_matches": same_content}
    if not same_content:
        if was != here or signed["kind"] != record["kind"]:
            raise mismatch("other_content", f"This is the signature of something else: {was}",
                           "Use the .jws the publisher made for this one.", **facts)
        raise mismatch("content_differs", f"This is not the content that was signed as {was}",
                       "Get it again from the publisher. One changed byte is enough, as when an editor has saved a text file again.", **facts)
    if signed["kind"] != record["kind"]:
        if signed["kind"] == "url":
            raise mismatch("kind_differs", f"The content is what was signed, as the web page {was}",
                           f"Check your copy with --url {was}, if that is the page you mean.", **facts)
        raise mismatch("kind_differs", f"The content is what was signed, as the file {was} and not as a web page",
                       f"Save the page as {was} and check the file.", **facts)
    if record["kind"] == "url":
        raise mismatch("url_differs", f"The content is what was signed, for the address {was}",
                       "Give the address exactly as it was signed, if that is the page you mean.", **facts)
    raise mismatch("name_differs", f"The content is what was signed, under the name {was}. This file is called {here}",
                   f"Rename your copy to {was} and check again, if that is the file you meant to get. "
                   "The name is signed so that an old release cannot pass as a new one.", **facts)


def verify(token: str, record: dict, keys: dict, pin: str | None = None) -> str:
    """Check the encoded segments as they came, then every field against what is here. Returns the key fingerprint."""
    validate_record(record)
    token = token.rstrip("\r\n") if isinstance(token, str) else ""
    if token.lstrip().startswith("{"):
        # A JWS can also be written as JSON, with room for several signatures. Asking for the file again gives the same one.
        raise invalid("invalid_signature_file", "This signature is written as JSON. aamio sign writes one line and does not read this kind",
                      "Check it with the tool the publisher names for it.")
    if len(token) > MAX_JWS or token.count(".") != 2:
        raise _bad_token("it is not three parts within 16384 characters")
    header, payload, signature = token.split(".")
    try:
        protected = _object(_decode(header))
        kid = protected.get("kid")
        _decode(kid, 32)
        body, raw = _decode(payload), _decode(signature, 64)
    except ValueError as exc:
        raise _bad_token(exc) from None
    if protected != {"typ": TYPE, "alg": ALG, "kid": kid}:
        raise _bad_token("it is in another format")
    if pin is not None and pin != kid:
        raise mismatch("key_not_expected", "The signature was made with another key than the one you expect",
                       "Compare the key fingerprint with the publisher, in another way than where you got the file.", kid=kid)
    key = find_key(keys, kid)
    try:
        key.verify((header + "." + payload).encode("ascii"), raw)
    except BadSignatureError:
        raise mismatch("signature_invalid", "The signature was not made with the publisher's key, or it has been changed",
                       "Check that the signature is the whole line in the .jws file, character for character. If it is, do not use this copy, and get the file and its .jws again from the publisher.", kid=kid) from None
    try:
        signed = _object(body)
        _check(signed)
    except ValueError as exc:
        raise _bad_token(exc) from None
    _compare(signed, record)
    return kid

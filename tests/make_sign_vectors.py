"""Makes tests/sign_vectors.json: what a publisher's signature on a file or a web page is, and what every client answers
when it checks one against a key list.

    python -B tests/make_sign_vectors.py [file to write]

The format is described in addons/sign/src/aamio_sign/signatures.py. Every answer below is written by hand, and the file
is only made when that reference gives the same ones. addons/sign/tests/test_sign_vectors.py holds the reference to the
file, and aamio-dotnet is tested against a copy of it: testdata/sign_vectors.json there is this file byte for byte, so
after a change here the file is made again and copied.

Every key is synthetic and known to everyone who reads this. The first one is the example key of RFC 8037, whose
thumbprint is printed there. The source is plain ASCII on purpose: a character outside ASCII is written as chr(its number).
"""
import base64
import hashlib
import json
import sys
from pathlib import Path

checkout = Path(__file__).resolve().parent.parent
target = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else checkout / "tests" / "sign_vectors.json"
sys.path[:0] = [str(checkout / "src"), str(checkout / "addons" / "sign" / "src")]

from nacl.signing import SigningKey  # noqa: E402

from aamio.crypto import b64url, unb64url  # noqa: E402
from aamio_sign import operations, signatures, web  # noqa: E402
from aamio_sign.errors import Refused  # noqa: E402

RFC = SigningKey(unb64url("nWGxne_9WmC6hEr0kuwsxERJxWl7MmkZcDusAxyuf2A"))
RFC_KID = "kPrK_qmxVWaYVA9wwBF6Iuo3vVzz7TxHCTwXBygrS4k"
PUBLISHER, OTHER, THIRD = (SigningKey(hashlib.sha256(b"aamio sign vector: " + name).digest()) for name in (b"publisher", b"other", b"third"))
KID, OTHER_KID = (signatures.thumbprint(key.verify_key) for key in (PUBLISHER, OTHER))
CONTENT = b"abc"
FILE = {"kind": "file", "name": "addon.zip", "size": 3, "sha256": hashlib.sha256(CONTENT).hexdigest()}
PAGE = {"kind": "url", "url": "https://publisher.example/news?lang=no", "size": 3, "sha256": FILE["sha256"]}
ELSE = hashlib.sha256(b"abd").hexdigest()
BLAAB = "bl" + chr(0xe5) + "b" + chr(0xe6) + "r.txt"
ORDER = 2 ** 252 + 27742317777372353535851937790883648493


def text(value):
    return json.dumps(value, separators=(",", ":"))


def token(header=None, payload=None, key=PUBLISHER, sign=None):
    """A compact JWS with these texts in it, signed for real, so only the part under test is wrong."""
    header = header if header is not None else text({"alg": "Ed25519", "kid": KID, "typ": "aamio-sign-v1+jws"})
    payload = payload if payload is not None else text(dict(sorted(FILE.items())))
    message = b64url(header.encode("utf-8", "surrogatepass")) + "." + b64url(payload.encode("utf-8", "surrogatepass"))
    return message + "." + b64url((sign or (lambda data: key.sign(data).signature))(message.encode("ascii")))


def head(**change):
    fields = dict({"alg": "Ed25519", "kid": KID, "typ": "aamio-sign-v1+jws"}, **change)
    return text({name: value for name, value in fields.items() if value is not Ellipsis})


def body(**change):
    fields = dict(FILE, **change)
    return text({name: value for name, value in fields.items() if value is not Ellipsis})


def entry(key=PUBLISHER, **change):
    fields = dict(signatures.jwks(key.verify_key)["keys"][0], **change)
    return {name: value for name, value in fields.items() if value is not Ellipsis}


def keys(*entries, **more):
    return text(dict({"keys": list(entries)}, **more))


def nested(levels):
    return "[" * levels + "]" * levels


def filled(length):
    """A real signature of exactly this many characters. White space after the JSON fills it up."""
    for spaces in range(4):
        header = head() + " " * spaces
        room = length - len(b64url(header.encode())) - 88  # two full stops and 86 characters of signature
        if room % 4 != 1:  # no number of bytes has that many characters in base64url
            return token(header, body().ljust(room * 3 // 4))


GOOD = token()
LIST = keys(entry())
HEADER, PAYLOAD, SIGNATURE = GOOD.split(".")
RAW = unb64url(SIGNATURE)
RSA = {"kty": "RSA", "n": b64url(b"\xc3" * 256), "e": "AQAB", "kid": "2026-token-key", "alg": "RS256", "use": "sig"}
P256 = {"kty": "EC", "crv": "P-256", "x": b64url(b"\x11" * 32), "y": b64url(b"\x22" * 32), "kid": "p256"}
X25519 = {"kty": "OKP", "crv": "X25519", "x": entry()["x"], "use": "enc"}
ED448 = {"kty": "OKP", "crv": "Ed448", "x": b64url(b"\x33" * 57), "alg": "Ed448"}
# The same 32 bytes in another spelling: the last character carries two bits past them.
LAST = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
SPELLED = entry()["x"][:-1] + LAST[LAST.index(entry()["x"][-1]) + 1]
# The neutral point as a key. A check that does not look for it takes a signature of nothing over any content.
NEUTRAL = b64url(b"\x01" + bytes(31))
NEUTRAL_KID = b64url(hashlib.sha256(text({"crv": "Ed25519", "kty": "OKP", "x": NEUTRAL}).encode()).digest())
OK, NO, BAD = "verified", "mismatch", "invalid"

checks = [
    # The signature file.
    ("a signed file", GOOD, FILE, LIST, None, OK, None),
    ("a signed page", token(payload=text(PAGE)), PAGE, LIST, None, OK, None),
    ("members in another order and white space in the JSON", token('{ "typ":"aamio-sign-v1+jws",\n"kid":"' + KID + '", "alg":"Ed25519"}', '{"size": 3, "sha256": "' + FILE["sha256"] + '", "name": "addon.zip", "kind": "file"}'), FILE, LIST, None, OK, None),
    ("a name written with escapes", token(payload='{"kind":"file","name":"addon\\u002ezip","size":3,"sha256":"' + FILE["sha256"] + '"}'), FILE, LIST, None, OK, None),
    ("a line break after the signature", GOOD + "\n", FILE, LIST, None, OK, None),
    ("a Windows line break after the signature", GOOD + "\r\n", FILE, LIST, None, OK, None),
    ("16384 characters", filled(16384), FILE, LIST, None, OK, None),
    ("16385 characters", filled(16385), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a space after the signature", GOOD + " ", FILE, LIST, None, BAD, "invalid_signature_file"),
    ("nothing at all", "", FILE, LIST, None, BAD, "invalid_signature_file"),
    ("two parts", HEADER + "." + PAYLOAD, FILE, LIST, None, BAD, "invalid_signature_file"),
    ("four parts", GOOD + "." + SIGNATURE, FILE, LIST, None, BAD, "invalid_signature_file"),
    ("three empty parts", "..", FILE, LIST, None, BAD, "invalid_signature_file"),
    ("padding", GOOD + "=", FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a signature that is one byte short", HEADER + "." + PAYLOAD + "." + b64url(RAW[:-1]), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a signature in another spelling of the same bytes", GOOD[:-1] + LAST[LAST.index(GOOD[-1]) + 1], FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a header that is not JSON", b64url(b"abc") + "." + PAYLOAD + "." + SIGNATURE, FILE, LIST, None, BAD, "invalid_signature_file"),
    ("no key in the header", token(head(kid=...)), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a key name of another shape in the header", token(head(kid="2026-key")), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("alg none", token(head(alg="none")), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("the older name of the algorithm in the header", token(head(alg="EdDSA")), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a token of another type", token(head(typ="JWT")), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a header that points to other keys", token(head(jku="https://elsewhere.example/keys.json")), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a header that names alg twice", token('{"alg":"none",' + head()[1:]), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("another member in the payload", token(payload=body(note="new")), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a payload without a size", token(payload=body(size=...)), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a payload with a name and an address", token(payload=body(url=PAGE["url"])), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a payload of an unknown kind", token(payload=body(kind="text")), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a payload that names size twice", token(payload='{"size":4,' + body()[1:]), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a size with a decimal point", token(payload=body().replace('"size":3', '"size":3.0')), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a size with an exponent", token(payload=body().replace('"size":3', '"size":3e0')), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a size that is true", token(payload=body(size=True)), dict(FILE, size=1), LIST, None, BAD, "invalid_signature_file"),
    ("a size in quotes", token(payload=body(size="3")), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a negative size", token(payload=body(size=-1)), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a size of 2**53", token(payload=body(size=2 ** 53)), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a digest in capitals", token(payload=body(sha256=FILE["sha256"].upper())), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a signed name with a folder", token(payload=body(name="../addon.zip")), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a signed name with half a character", token(payload=body().replace("addon.zip", "\\ud800.zip")), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a signed address without https", token(payload=text(dict(PAGE, url="http://publisher.example/"))), PAGE, LIST, None, BAD, "invalid_signature_file"),
    ("a payload with a byte order mark", token(payload=chr(0xfeff) + body()), FILE, LIST, None, BAD, "invalid_signature_file"),
    ("a payload that is a list", token(payload="[" + body() + "]"), FILE, LIST, None, BAD, "invalid_signature_file"),
    # The signature itself.
    ("a signature of zeros", HEADER + "." + PAYLOAD + "." + b64url(bytes(64)), FILE, LIST, None, NO, "signature_invalid"),
    ("a payload changed after signing", HEADER + "." + b64url(body(size=4).encode()) + "." + SIGNATURE, FILE, LIST, None, NO, "signature_invalid"),
    ("signed by another key in this key's name", token(key=OTHER), FILE, LIST, None, NO, "signature_invalid"),
    ("a second signature made from the first, with s above the group order", HEADER + "." + PAYLOAD + "." + b64url(RAW[:32] + (int.from_bytes(RAW[32:], "little") + ORDER).to_bytes(32, "little")), FILE, LIST, None, NO, "signature_invalid"),
    ("a key of small order, which would accept any content", token(head(kid=NEUTRAL_KID), sign=lambda message: b"\x01" + bytes(63)), FILE, keys({"kty": "OKP", "crv": "Ed25519", "x": NEUTRAL}), None, NO, "signature_invalid"),
    # What was signed against what is here.
    ("changed content", GOOD, dict(FILE, sha256=ELSE), LIST, None, NO, "content_differs"),
    ("another size", GOOD, dict(FILE, size=4), LIST, None, NO, "content_differs"),
    ("a renamed file", GOOD, dict(FILE, name="addon (1).zip"), LIST, None, NO, "name_differs"),
    ("a name in other letters", GOOD, dict(FILE, name="Addon.zip"), LIST, None, NO, "name_differs"),
    ("the signature of another file", GOOD, dict(FILE, name="other.zip", sha256=ELSE), LIST, None, NO, "other_content"),
    ("a page at another address", token(payload=text(PAGE)), dict(PAGE, url="https://publisher.example/news"), LIST, None, NO, "url_differs"),
    ("a changed page", token(payload=text(PAGE)), dict(PAGE, sha256=ELSE), LIST, None, NO, "content_differs"),
    ("a page checked as a file", token(payload=text(PAGE)), dict(FILE, name="news.html"), LIST, None, NO, "kind_differs"),
    ("a file checked as a page", GOOD, PAGE, LIST, None, NO, "kind_differs"),
    ("a changed file checked as a page", GOOD, dict(PAGE, sha256=ELSE), LIST, None, NO, "other_content"),
    # The key the reader expects.
    ("the expected key", GOOD, FILE, LIST, KID, OK, None),
    ("another key than the expected one", GOOD, FILE, keys(entry(), entry(OTHER)), OTHER_KID, NO, "key_not_expected"),
    # The key list. RFC 7517 says to ignore what is not understood.
    ("another publisher's list", GOOD, FILE, keys(entry(OTHER)), None, NO, "key_not_listed"),
    ("an empty list, which withdraws every key", GOOD, FILE, keys(), None, NO, "key_not_listed"),
    ("a list with a newer key first", GOOD, FILE, keys(entry(OTHER), entry()), None, OK, None),
    ("a list that also has an RSA key", GOOD, FILE, keys(RSA, entry()), None, OK, None),
    ("a list that also has keys on other curves", GOOD, FILE, keys(P256, X25519, ED448, entry()), None, OK, None),
    ("a list that also has a key type nobody knows yet", GOOD, FILE, keys({"kty": "AKP", "alg": "ML-DSA-65", "pub": "AAAA"}, {}, entry()), None, OK, None),
    ("a list with members nobody knows yet", GOOD, FILE, keys(entry(nbf=1.5, x5c=None), issuer={"name": BLAAB}), None, OK, None),
    ("a key without a kid", GOOD, FILE, keys(entry(kid=...)), None, OK, None),
    ("a key under the publisher's own kid", GOOD, FILE, keys(entry(kid="release-2026")), None, OK, None),
    ("another key under this key's kid", GOOD, FILE, keys(entry(OTHER, kid=KID)), None, NO, "key_not_listed"),
    ("a key without use and alg", GOOD, FILE, keys(entry(use=..., alg=...)), None, OK, None),
    ("the older name of the algorithm in the list", GOOD, FILE, keys(entry(alg="EdDSA")), None, OK, None),
    ("a key that a browser exported", GOOD, FILE, keys({"crv": "Ed25519", "ext": True, "key_ops": ["verify"], "kty": "OKP", "x": entry()["x"]}), None, OK, None),
    ("a key that is only for signing", GOOD, FILE, keys(entry(key_ops=["sign"])), None, NO, "key_not_listed"),
    ("key_ops that is not a list", GOOD, FILE, keys(entry(key_ops="verify")), None, NO, "key_not_listed"),
    ("a key for encryption", GOOD, FILE, keys(entry(use="enc")), None, NO, "key_not_listed"),
    ("a key with use null", GOOD, FILE, keys(entry(use=None)), None, NO, "key_not_listed"),
    ("a key for another algorithm", GOOD, FILE, keys(entry(alg="ES256")), None, NO, "key_not_listed"),
    ("a key that is one byte short", GOOD, FILE, keys(entry(x=b64url(bytes(PUBLISHER.verify_key)[:31]))), None, NO, "key_not_listed"),
    ("a key in another spelling of the same bytes", GOOD, FILE, keys(entry(x=SPELLED)), None, NO, "key_not_listed"),
    ("a key with padding", GOOD, FILE, keys(entry(x=entry()["x"] + "=")), None, NO, "key_not_listed"),
    ("the same key twice", GOOD, FILE, keys(entry(), entry(kid="again")), None, OK, None),
    ("the key once for encryption and once for signatures", GOOD, FILE, keys(entry(use="enc"), entry()), None, OK, None),
    ("a list with the private half of the key", GOOD, FILE, keys(entry(d=b64url(bytes(PUBLISHER)))), None, BAD, "private_key_published"),
    ("a list with the private half in a second entry", GOOD, FILE, keys(entry(), entry(kid="backup", use="enc", d="x")), None, BAD, "private_key_published"),
    ("a list with the private half of another key", GOOD, FILE, keys(entry(OTHER, d=b64url(bytes(OTHER))), entry()), None, OK, None),
    ("a list of 64 keys", GOOD, FILE, keys(*[entry(OTHER)] * 63, entry()), None, OK, None),
    ("a list of 65 keys", GOOD, FILE, keys(*[entry(OTHER)] * 64, entry()), None, BAD, "invalid_key_list"),
    ("an entry that is not an object", GOOD, FILE, keys(entry(), "key"), None, BAD, "invalid_key_list"),
    ("no keys in the document", GOOD, FILE, text({"key": entry()}), None, BAD, "invalid_key_list"),
    ("keys that is an object", GOOD, FILE, text({"keys": {"0": entry()}}), None, BAD, "invalid_key_list"),
    ("a document that is a list", GOOD, FILE, text([entry()]), None, BAD, "invalid_key_list"),
    ("a web page instead of a list", GOOD, FILE, "<!doctype html><title>Not found</title>", None, BAD, "invalid_key_list"),
    ("an empty document", GOOD, FILE, "", None, BAD, "invalid_key_list"),
    ("keys twice in the document", GOOD, FILE, '{"keys":[],' + LIST[1:], None, BAD, "invalid_key_list"),
    ("a member twice in a key of another kind", GOOD, FILE, '{"keys":[{"kty":"RSA","kty":"EC"},' + LIST[9:], None, BAD, "invalid_key_list"),
    ("a list with a byte order mark", GOOD, FILE, chr(0xfeff) + LIST, None, BAD, "invalid_key_list"),
    ("text after the list", GOOD, FILE, LIST + "x", None, BAD, "invalid_key_list"),
    ("a comma after the last key", GOOD, FILE, LIST[:-2] + ",]}", None, BAD, "invalid_key_list"),
    ("a number that is not finite", GOOD, FILE, LIST[:-1] + ',"n":1e999}', None, BAD, "invalid_key_list"),
    ("the word NaN", GOOD, FILE, LIST[:-1] + ',"n":NaN}', None, BAD, "invalid_key_list"),
    ("an integer of 2**53 - 1", GOOD, FILE, LIST[:-1] + ',"n":9007199254740991}', None, OK, None),
    ("an integer of 2**53", GOOD, FILE, LIST[:-1] + ',"n":9007199254740992}', None, BAD, "invalid_key_list"),
    ("16 levels", GOOD, FILE, LIST[:-1] + ',"n":' + nested(15) + "}", None, OK, None),
    ("17 levels", GOOD, FILE, LIST[:-1] + ',"n":' + nested(16) + "}", None, BAD, "invalid_key_list"),
    ("65536 bytes", GOOD, FILE, (LIST, 65536), None, OK, None),
    ("65537 bytes", GOOD, FILE, (LIST, 65537), None, BAD, "invalid_key_list"),
    ("a list that is not UTF-8", GOOD, FILE, LIST[:-1].encode() + b',"n":"\xff"}', None, BAD, "invalid_key_list"),
    # What the caller asks for.
    ("a digest in capitals from the caller", GOOD, dict(FILE, sha256=FILE["sha256"].upper()), LIST, None, BAD, "invalid_record"),
    ("a name with a folder from the caller", GOOD, dict(FILE, name="files/addon.zip"), LIST, None, BAD, "invalid_record"),
    ("a negative size from the caller", GOOD, dict(FILE, size=-1), LIST, None, BAD, "invalid_record"),
]

names = {
    "valid": ["a", "addon.zip", BLAAB, "a b", "...", ".jws", "a\"b'c", "a:b", "x" * 1024, chr(0xe5) * 512, chr(0x1f44b) + ".txt"],
    "invalid": ["", ".", "..", "a/b", "a\\b", "/", "a\x00b", "a\nb", "a\tb", "a\x1fb", "a\x7fb", "x" * 1025, chr(0xe5) * 513],
}
urls = {
    "valid": ["https://publisher.example", "https://publisher.example/", "https://publisher.example?x=1", "https://Publisher.Example:443/a%20b?x=1&y=2",
              "https://a.b.c.example/~x/(1);v=2,3!*'$@:=+", "https://publisher.example/?", "https://publisher.example/a?b?c/d", "https://publisher.example/" + "a" * (8187 - 26)],
    "invalid": ["", "publisher.example/", "//publisher.example/", "http://publisher.example/", "HTTPS://publisher.example/", "https:/publisher.example/", "https://publisher.example:80/",
                "https://publisher.example:/", "https://publisher.example:4430/", "https://a@publisher.example/", "https://@publisher.example/", "https://publisher.example/#", "https://publisher.example/#a",
                "https://publisher.example/" + chr(0xe5), "https://publisher.example/a b", "https://publisher.example/%", "https://publisher.example/%2", "https://publisher.example/%zz", "https://publisher.example/a\\b",
                "https://publisher.example/\"", "https://publisher.example/<a>", "https://publisher.example/{a}", "https://publisher.example/a|b", "https://publisher.example/a^b", "https://publisher.example/`",
                "https://publisher.example/a\n", " https://publisher.example/", "https://publisher/", "https://publisher.example./", "https://127.0.0.1/", "https://127.1/", "https://0x7f000001/", "https://[::1]/",
                "https://xn--nxasmq6b.example/", "https://printer.local/", "https://a.localhost/", "https://a.internal/", "https://a.onion/", "https://-a.example/", "https://a..example/",
                "https://publisher.example/" + "a" * (8188 - 26)],
}
signed = [
    ("a file", PUBLISHER, FILE),
    ("an empty file", PUBLISHER, dict(FILE, size=0, sha256=hashlib.sha256(b"").hexdigest())),
    ("the largest size", PUBLISHER, dict(FILE, size=2 ** 53 - 1)),
    ("a name with letters outside ASCII", PUBLISHER, dict(FILE, name=BLAAB)),
    ("a name with a quote and a character outside the basic plane", PUBLISHER, dict(FILE, name="a\"b<c>&" + chr(0x1f44b) + ".txt")),
    ("a page", PUBLISHER, PAGE),
    ("a file with the key of RFC 8037", RFC, FILE),
]


def answer(token_text, record, listed, pin):
    try:
        keys_read = signatures.load_jwks(listed if isinstance(listed, bytes) else listed.encode("utf-8"))
        return "verified", None, signatures.verify(token_text, record, keys_read, pin)
    except Refused as refused:
        return refused.status, refused.reason, None


rows = []
for case, tok, record, listed, pin, status, reason in checks:
    row = {"case": case, "token": tok, "record": record}
    raw = listed
    if isinstance(listed, tuple):
        row["keys"], row["keys_padded_to"] = listed
        raw = listed[0] + " " * (listed[1] - len(listed[0]))
    elif isinstance(listed, bytes):
        row["keys_b64"] = base64.b64encode(listed).decode("ascii")
    else:
        row["keys"] = listed
    if pin is not None:
        row["kid"] = pin
    row["status"] = status
    if reason is not None:
        row["reason"] = reason
    said = answer(tok, record, raw, pin)
    assert said[:2] == (status, reason) and (status != OK or said[2] == KID), (case, said, status, reason)
    rows.append(row)
assert len({row["case"] for row in rows}) == len(rows)
assert [len(row["token"]) for row in rows if row["case"].endswith("characters")] == [16384, 16385]

for value, right in [(name, True) for name in names["valid"]] + [(name, False) for name in names["invalid"]]:
    try:
        signatures.validate_record(dict(FILE, name=value))
        assert right, value
    except Refused:
        assert not right, value
for value, right in [(url, True) for url in urls["valid"]] + [(url, False) for url in urls["invalid"]]:
    try:
        web.validate_url(value)
        assert right, value
    except Refused:
        assert not right, value
assert signatures.thumbprint(RFC.verify_key) == RFC_KID, "RFC 8037 A.3 prints another thumbprint"

document = {
    "about": "Shared vectors for a publisher's signature on a file or a web page, aamio-sign-v1+jws. A client that takes the format up "
             "gives the same status and reason, the same signature bytes, the same key fingerprint and the same key list. Every key is "
             "synthetic and public. keys_padded_to is the number of bytes to fill the key list up to with spaces.",
    "path": operations.KEY_PATH,
    "publishers": [{"case": case, "seed": bytes(key).hex(), "key": b64url(bytes(key.verify_key)), "kid": signatures.thumbprint(key.verify_key)}
                   for case, key in (("the key of RFC 8037, whose thumbprint is printed there", RFC), ("publisher", PUBLISHER), ("other", OTHER))],
    "key_files": [{"case": case, "keys": [b64url(bytes(key.verify_key)) for key in held], "text": signatures.key_file(*(key.verify_key for key in held)).decode("ascii")}
                  for case, held in (("one key", (PUBLISHER,)), ("two keys during a change of key", (PUBLISHER, OTHER)), ("no key, which withdraws every key", ()))],
    "names": names,
    "urls": urls,
    "signed": [{"case": case, "seed": bytes(key).hex(), "record": record, "token": signatures.sign(key, record)} for case, key, record in signed],
    "checks": rows,
}
target.write_text(json.dumps(document, indent=1, ensure_ascii=True) + "\n", encoding="ascii", newline="\n")
print("%s: %d checks, %d names, %d addresses" % (target.name, len(rows), len(names["valid"]) + len(names["invalid"]), len(urls["valid"]) + len(urls["invalid"])))

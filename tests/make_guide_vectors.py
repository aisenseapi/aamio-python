"""Makes testdata/guide_vectors.json: guides that are verified and guides that are not, for aamio guide verify in every client.

    python3 tests/make_guide_vectors.py FILE [FILE ...]     # writes the same bytes to each

aamio-js is tested against the same file, byte for byte, so after a change here write both. Each case is what the check
would be given, the files by their address and the TXT records by their name, with only what differs from the first one
written out: null is a file that answers HTTP 404, and a name whose servers gave no answer. known is what the folder
beside the home holds before. A case says the status and the error_code it has to end with, and for some how many
domains match and how each file stands.

signatures is for a client with an Ed448 check of its own. The first ones are those of RFC 8032, 7.4, and OpenSSL has
judged them all, but for a key or a first half of small order. Those are refused whatever it says: a key like that fits
signatures nobody made with it, and of a first half of order 4 OpenSSL 3.0 says yes and 3.5 no.

released is what each client carries, so that a client left behind at a release fails its own tests.

Needs cryptography, for Ed448 from OpenSSL, so that no client is tested against signatures it made itself. Nothing else
here is a real key, a real guide or a real proof: every seed is made of a line of text.
"""

import base64
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed448 import Ed448PrivateKey, Ed448PublicKey
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src" / "aamio"))
import ed448 as points      # for the odd points below, and never to judge one

ORIGIN = "https://aamio.at"
GUIDE, SIGNED, LINK = ORIGIN + "/llms.txt", ORIGIN + "/llms.txt.jws", ORIGIN + "/llms.txt.jws.verifyum.json"
PATHS = ("/llms-verify.md", "/api.md", "/llms-full.txt")
DOMAINS = ("aamio.at", "aamio.no", "aamio.pl", "aamio.org", "aamio.la")
REGISTRY = "https://verifyum.com/.well-known/verifyum-service-keys.json"
MIRRORS = "Aamio-Guide-Mirrors: " + " ".join(DOMAINS)
MODE = "Aamio-Guide-Mode: single-production-v1"
DAY = 86400
AT = 1800000000                 # when the first guide here is signed
PROOF = "7" + "0123456789abcdefghjkmnpqr"

# What every client carries: the keys of AI SENSE AS, and the newest guide when they were last released.
RELEASED = {
    "keys": {"k1": "cApYt8TZwMtJcK_6sbFjIAE5vu9aF1cihhnOtAO79M5qH_oLVYvxqoG6rSjxYKx-j9d2A8DhV9YA",
             "k2": "LwYG8kNI0wPevkJH1PnCGd3rupSR_IB0bYgKq_OafkQ82UdBjPphzdNSwpXmhVaptvr5N8Rck28A",
             "k3": "A6JuroptN7IT436WFlPdf5thSzCCceH0hjNrq21iWvMlYrbGnIAemMOQyQlk9CqT86wOqmJGQ6kA"},
    "newest": [2026123003, "17bc2a2496a6ce785eb86f183e44ea976fc99bbeabbf47ed45d307deb6e9f671"],
}

RFC = [
    ("Blank", "5fd7449b59b461fd2ce787ec616ad46a1da1342485a70e1f8a0ea75d80e96778edf124769b46c7061bd6783df1e50f6cd1fa1abeafe8256180",
     "", ("533a37f6bbe457251f023c0d88f976ae2dfb504a843e34d2074fd823d41a591f2b233f034f628281f2fd7a22ddd47d7828c59bd0a21bfd3980"
         "ff0d2028d4b18a9df63e006c5d1c2d345b925d8dc00b4104852db99ac5c7cdda8530a113a0f4dbb61149f05a7363268c71d95808ff2e652600")),
    ("1 octet", "43ba28f430cdff456ae531545f7ecd0ac834a55d9358c0372bfa0c6c6798c0866aea01eb00742802b8438ea4cb82169c235160627b4c3a9480",
     "03", ("26b8f91727bd62897af15e41eb43c377efb9c610d48f2335cb0bd0087810f4352541b143c4b981b7e18f62de8ccdf633fc1bf037ab7cd77980"
         "5e0dbcc0aae1cbcee1afb2e027df36bc04dcecbf154336c19f0af7e0a6472905e799f1953d2a0ff3348ab21aa4adafd1d234441cf807c03a00")),
    ("1 octet (with context)", "43ba28f430cdff456ae531545f7ecd0ac834a55d9358c0372bfa0c6c6798c0866aea01eb00742802b8438ea4cb82169c235160627b4c3a9480",
     "03", ("d4f8f6131770dd46f40867d6fd5d5055de43541f8c5e35abbcd001b32a89f7d2151f7647f11d8ca2ae279fb842d607217fce6e042f6815ea00"
         "0c85741de5c8da1144a6a1aba7f96de42505d7a7298524fda538fccbbb754f578c1cad10d54d0d5428407e85dcbc98a49155c13764e66c3c00")),
    ("11 octets", "dcea9e78f35a1bf3499a831b10b86c90aac01cd84b67a0109b55a36e9328b1e365fce161d71ce7131a543ea4cb5f7e9f1d8b00696447001400",
     "0c3e544074ec63b0265e0c", ("1f0a8888ce25e8d458a21130879b840a9089d999aaba039eaf3e3afa090a09d389dba82c4ff2ae8ac5cdfb7c55e94d5d961a29fe0109941e00"
         "b8dbdeea6d3b051068df7254c0cdc129cbe62db2dc957dbb47b51fd3f213fb8698f064774250a5028961c9bf8ffd973fe5d5c206492b140e00")),
    ("12 octets", "3ba16da0c6f2cc1f30187740756f5e798d6bc5fc015d7c63cc9510ee3fd44adc24d8e968b6e46e6f94d19b945361726bd75e149ef09817f580",
     "64a65f3cdedcdd66811e2915", ("7eeeab7c4e50fb799b418ee5e3197ff6bf15d43a14c34389b59dd1a7b1b85b4ae90438aca634bea45e3a2695f1270f07fdcdf7c62b8efeaf00"
         "b45c2c96ba457eb1a8bf075a3db28e5c24f6b923ed4ad747c3c9e03c7079efb87cb110d3a99861e72003cbae6d6b8b827e4e6c143064ff3c00")),
    ("13 octets", "b3da079b0aa493a5772029f0467baebee5a8112d9d3a22532361da294f7bb3815c5dc59e176b4d9f381ca0938e13c6c07b174be65dfa578e80",
     "64a65f3cdedcdd66811e2915e7", ("6a12066f55331b6c22acd5d5bfc5d71228fbda80ae8dec26bdd306743c5027cb4890810c162c027468675ecf645a83176c0d7323a2ccde2d80"
         "efe5a1268e8aca1d6fbc194d3f77c44986eb4ab4177919ad8bec33eb47bbb5fc6e28196fd1caf56b4e7e0ba5519234d047155ac727a1053100")),
    ("64 octets", "df9705f58edbab802c7f8363cfe5560ab1c6132c20a9f1dd163483a26f8ac53a39d6808bf4a1dfbd261b099bb03b3fb50906cb28bd8a081f00",
     ("bd0f6a3747cd561bdddf4640a332461a4a30a12a434cd0bf40d766d9c6d458e5512204a30c17d1f50b5079631f64eb3112182da30058354611"
         "13718d1a5ef944"), ("554bc2480860b49eab8532d2a533b7d578ef473eeb58c98bb2d0e1ce488a98b18dfde9b9b90775e67f47d4a1c3482058efc9f40d2ca033a080"
         "1b63d45b3b722ef552bad3b4ccb667da350192b61c508cf7b6b5adadc2c8d9a446ef003fb05cba5f30e88e36ec2703b349ca229c2670833900")),
]


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def raw(key):
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def seed(words, size):
    return hashlib.shake_256(("aamio guide vectors, " + words).encode("ascii")).digest(size)


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def when(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


CARDS = {slot: Ed448PrivateKey.from_private_bytes(seed(slot, 57)) for slot in ("k1", "k2", "k3", "k4")}
KEYS = {slot: b64(raw(CARDS[slot])) for slot in ("k1", "k2", "k3")}
SERVICE = Ed25519PrivateKey.from_private_bytes(seed("verifyum", 32))
OTHER_SERVICE = Ed25519PrivateKey.from_private_bytes(seed("another verifyum", 32))
NONCE = b64(seed("nonce", 32))
TEXTS = {path: "# %s\n\nA file the guide names.\n" % path for path in PATHS}


def names(paths=PATHS):
    return ["Aamio-Guide-SHA256: %s %s" % (hashlib.sha256(TEXTS[path].encode("ascii")).hexdigest(), path) for path in paths]


def guide(hosts=(MIRRORS, MODE), files=None, end="Last line.\n"):
    return "\n".join(["# aamio", "", *hosts, "", "Words, and \u00e6 in one of them.", "", *(names() if files is None else files), "", end])


def payload(text, **other):
    said = {"v": 1, "url": GUIDE, "seq": 7, "iat": AT, "exp": AT + 400 * DAY, "size": len(text.encode("utf-8")),
            "shake256": hashlib.shake_256(text.encode("utf-8")).hexdigest(32), **other}
    return compact(said)


def header(slot):
    return '{"alg":"Ed448","kid":"%s","typ":"aamio-doc+jws"}' % slot


def entry(said, slot, card=None, head=None, written=None):
    protected = b64((head or header(slot)).encode("ascii"))
    return {"protected": protected, "signature": b64(CARDS[card or slot].sign((protected + "." + (written or b64(said.encode("ascii")))).encode("ascii")))}


def jws(said, by=("k1", "k2")):
    return compact({"payload": b64(said.encode("ascii")), "signatures": [entry(said, slot) for slot in by]})


def link(nonce=NONCE, proof=PROOF):
    return '{"nonce":"%s","proof_id":"%s"}\n' % (nonce, proof)


def proof(signed, at=AT + 137, by=SERVICE, change=None, **anchor):
    """Verifyum's record for these signatures. change is what is done to it before the service signs it."""
    manifest = compact({"file": {"hash": {"algorithm": "sha256", "value": hashlib.sha256(signed.encode("utf-8")).hexdigest()}, "size": str(len(signed.encode("utf-8")))},
                        "nonce": NONCE, "protocol": "verifyum", "version": 2})
    commitment = hashlib.sha256(b"verifyum:commitment:v2\n" + manifest.encode("ascii")).hexdigest()
    record = {"schema": "https://verifyum.com/schema/proof-v2.json", "protocol": "verifyum", "version": 2, "proof_id": PROOF,
              "commitment": "sha256:" + commitment, "submitted_at": when(AT + 136),
              "anchor": {"provider": "solana", "network": "mainnet-beta", "transaction_signature": "5" * 88, "slot": 400000000, "block_time": at if isinstance(at, (str, type(None))) else when(at),
                         "anchor_address": "F" * 44, "memo": "verifyum:v2:id=%s;alg=sha256;commitment=%s" % (PROOF, commitment), "status": "finalized", **anchor}}
    if change:
        change(record)
    whole = json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    record["service_signature"] = {"algorithm": "ed25519", "key_id": "test-1", "value": b64(by.sign(whole.encode("utf-8")))}
    return record


def registry(**other):
    return compact({"schema": "https://verifyum.com/schema/service-key-registry-v1.json", "updated_at": when(AT), "keys": [
        {"algorithm": "ed25519", "key_id": "test-0", "network": "devnet", "public_key": b64(raw(OTHER_SERVICE)), "status": "retired", "created_at": when(AT - DAY)},
        {"algorithm": "ed25519", "key_id": "test-1", "network": "mainnet-beta", "public_key": b64(raw(SERVICE)), "status": "active", "created_at": when(AT - DAY), **other}]})


PROOF_AT = "https://%s.verifyum.com/.well-known/verifyum.json" % PROOF


def package(text=None, signed=None, record=None, **said):
    """A whole guide, its signatures and its proof made for each other, unless they are given."""
    text = guide() if text is None else text
    signed = jws(payload(text, **said)) if signed is None else signed
    return {GUIDE: text, SIGNED: signed, LINK: link(), PROOF_AT: compact(proof(signed, at=said.get("iat", AT) + 137) if record is None else record),
            REGISTRY: registry(), **{ORIGIN + path: words for path, words in TEXTS.items()}}


def package_id(files):
    return hashlib.sha256(b"".join(hashlib.sha256(files[url].encode("utf-8")).digest() for url in (GUIDE, SIGNED, LINK))).hexdigest()


BASE = package()
RECORDS = {}
for domain in DOMAINS:
    RECORDS["_aamio-sign." + domain] = ["v=aamio1; alg=Ed448; threshold=2; keys=3"]
    RECORDS.update(("%s._aamio-sign.%s" % (slot, domain), ["v=aamio1; pk=" + key]) for slot, key in KEYS.items())
CASES = []


def case(name, status="verified", code=None, files=None, **more):
    changed = {url: words for url, words in (files or {}).items() if BASE.get(url) != words}
    CASES.append({"name": name, "status": status, **({"error_code": code} if code else {}), **({"files": changed} if changed else {}), **more})


def invalid(name, code, files=None, **more):
    case(name, "invalid", code, files, **more)


def signed_as(text):
    """The signatures alone changed. The proof is for the ones that were, which is never reached."""
    return {SIGNED: text}


def dns(states):
    """The TXT records of some domains: gone is none at all, silent is no answer, and new is another set of keys."""
    changed = {}
    for domain, state in states.items():
        for name in RECORDS:
            if name.endswith("_aamio-sign." + domain):
                changed[name] = {"gone": [], "silent": None, "new": [RECORDS[name][0][:-1] + "x"]}[state]
    return changed


said = payload(guide())
one, two = entry(said, "k1"), entry(said, "k2")
P = b64(said.encode("ascii"))

case("the guide, its signatures and its proof")
case("with the three files it names", all=True, expect_files={path: "verified" for path in ("/llms.txt", "/llms.txt.jws", "/llms.txt.jws.verifyum.json", *PATHS)})
for by in (("k2", "k1"), ("k1", "k3"), ("k3", "k2")):
    case("signed by %s and %s" % by, files=package(signed=jws(said, by)))
case("the signatures in another layout, which is the same JSON", files=package(signed=json.dumps(json.loads(jws(said)), indent=2) + "\r\n\t "))
case("known here already", known=["7-" + package_id(BASE)])
case("newer than the one known here", known=["6-" + "a" * 64, "README"])
case("the very guide aamio was released with", newest=[7, package_id(BASE)])
case("a higher revision ends an old conflict", known=["6-" + "a" * 64, "6-" + "b" * 64])
case("in the second it is anchored", clock=AT + 137)
case("in its last second", clock=AT + 400 * DAY - 1)
case("anchored in the second it was signed", files=package(record=proof(BASE[SIGNED], at=AT)))
case("anchored after 300 seconds", files=package(record=proof(BASE[SIGNED], at=AT + 300)))
case("a proof by a retired key of Verifyum's", files={REGISTRY: registry(status="retired")})

# The signatures.
for name, text in {
    "one signature": compact({"payload": P, "signatures": [one]}),
    "three signatures": jws(said, ("k1", "k2", "k3")),
    "the same key twice": jws(said, ("k1", "k1")),
    "a key past the three": jws(said, ("k1", "k4")),
    "another algorithm named": compact({"payload": P, "signatures": [one, entry(said, "k2", head=header("k2").replace("Ed448", "Ed25519"))]}),
    "a header with its fields in another order": compact({"payload": P, "signatures": [one, entry(said, "k2", head='{"kid":"k2","alg":"Ed448","typ":"aamio-doc+jws"}')]}),
    "a header with one more field": compact({"payload": P, "signatures": [one, entry(said, "k2", head=header("k2")[:-1] + ',"crit":[]}')]}),
    "an unprotected header": compact({"payload": P, "signatures": [one, {**two, "header": {"kid": "k3"}}]}),
    "one more field": compact({"payload": P, "signatures": [one, two], "by": "me"}),
    "a payload named twice": '{"payload":"e30","payload":"%s","signatures":%s}' % (P, compact([one, two])),
    "something after the JSON": BASE[SIGNED] + "{}",
    "a byte order mark before it": "\ufeff" + BASE[SIGNED],
    "a signature with padding": compact({"payload": P, "signatures": [one, {**two, "signature": two["signature"] + "="}]}),
    "a signature a byte short": compact({"payload": P, "signatures": [one, {**two, "signature": b64(base64.urlsafe_b64decode(two["signature"])[:-1])}]}),
    "a page instead": "<!doctype html><title>404</title>",
    "nothing in it": "{}",
}.items():
    invalid("signatures: " + name, "guide_malformed", signed_as(text))
wrong = bytearray(base64.urlsafe_b64decode(two["signature"]))
wrong[3] ^= 1
invalid("signatures: a bit changed in the second", "guide_signature", signed_as(compact({"payload": P, "signatures": [one, {**two, "signature": b64(bytes(wrong))}]})))
invalid("signatures: the two changed about", "guide_signature", signed_as(compact({"payload": P, "signatures": [{**one, "signature": two["signature"]}, {**two, "signature": one["signature"]}]})))
invalid("signatures: a stranger's key under the name k1", "guide_signature", signed_as(compact({"payload": P, "signatures": [entry(said, "k1", card="k4"), two]})))
invalid("signatures: a higher revision written in afterwards", "guide_signature", signed_as(BASE[SIGNED].replace(P, b64(said.replace('"seq":7', '"seq":8').encode("ascii")))))

# What is signed.
for name, text in {
    "for another address": said.replace("aamio.at", "aamio.la"),
    "in a second version": said.replace('"v":1', '"v":2'),
    "revision 0": said.replace('"seq":7', '"seq":0'),
    "a revision with a zero before it": said.replace('"seq":7', '"seq":07'),
    "a revision in quotes": said.replace('"seq":7', '"seq":"7"'),
    "a revision past 2147483647": said.replace('"seq":7', '"seq":2147483648'),
    "a revision as a decimal": said.replace('"seq":7', '"seq":7.0'),
    "one field more": said[:-1] + ',"note":""}',
    "one field twice": said.replace('"seq":7', '"seq":7,"seq":7'),
    "with spaces": said.replace(",", ", "),
    "a digest in capitals": said[:-66] + said[-66:].upper(),
    "with a line after it": said + "\n",
}.items():
    invalid("payload: " + name, "guide_malformed", signed_as(jws(text)))
LETTERS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
assert len(said) % 3, "there are no bits to spare in this payload, so make the guide a byte longer"
loose = P[:-1] + LETTERS[LETTERS.index(P[-1]) + 1]
invalid("payload: the same bytes in another spelling", "guide_malformed",
        signed_as(compact({"payload": loose, "signatures": [entry(said, slot, written=loose) for slot in ("k1", "k2")]})))
invalid("the text changed, and as long as before", "guide_changed", {GUIDE: BASE[GUIDE].replace("Last", "Lost")})
invalid("the text a byte longer", "guide_changed", {GUIDE: BASE[GUIDE] + "\n"})
invalid("the text without its last byte", "guide_changed", {GUIDE: BASE[GUIDE][:-1]})
invalid("the text with other line ends", "guide_changed", {GUIDE: BASE[GUIDE].replace("\n", "\r\n")})
for days, more in ((400, 1), (400, -1), (399, 0), (800, 0)):
    invalid("signed for %d days and %d seconds" % (days, more), "guide_policy", package(exp=AT + days * DAY + more))

# The guide's own lines.
for name, hosts in {
    "no line about the hosts": (MODE,),
    "no line about the mode": (MIRRORS,),
    "another set of hosts": (MIRRORS.replace(" aamio.la", ""), MODE),
    "a second line about the hosts": (MIRRORS, MIRRORS, MODE),
    "a second one in small letters": (MIRRORS, MODE, MIRRORS.lower()),
    "a second one a few spaces in": (MIRRORS, MODE, "   " + MODE.replace("single", "any")),
    "a line about one host": (MIRRORS, MODE, "Aamio-Guide-Host: aamio.pl"),
    "another mode": (MIRRORS, MODE.replace("single-production-v1", "single-production-v2")),
}.items():
    invalid("hosts: " + name, "guide_policy", package(guide(hosts)))

# Time.
case("in the second it runs out", "expired", "guide_expired", clock=AT + 400 * DAY)
case("long after", "expired", "guide_expired", clock=AT + 4000 * DAY)
case("by a clock from before it was signed", "unavailable", "clock_behind", clock=AT - 1)
case("by a clock from before it was anchored", "unavailable", "clock_behind", clock=AT + 136)
case("by a clock that starts in 1970", "unavailable", "clock_behind", clock=3)

# What is known here.
invalid("older than the one known here", "guide_older", known=["8-" + "a" * 64])
invalid("older than the one aamio was released with", "guide_older", newest=[8, "a" * 64])
invalid("older, and run out as well", "guide_older", known=["8-" + "a" * 64], clock=AT + 500 * DAY)
invalid("another guide with the revision known here", "guide_conflict", known=["7-" + "a" * 64])
invalid("another guide with the revision aamio was released with", "guide_conflict", newest=[7, "a" * 64])
invalid("this one and another with its revision, both known", "guide_conflict", known=["7-" + "a" * 64, "7-" + package_id(BASE)])

# DNS. A domain with no record says no more about the keys than one that gives no answer. One with another record speaks against them.
case("three domains, the guide's own among them", dns=dns({"aamio.no": "gone", "aamio.org": "new"}), matching=3)
case("three domains, and two that do not answer", dns=dns({"aamio.pl": "silent", "aamio.la": "silent"}), matching=3)
invalid("two domains, and three with other keys", "dns_mismatch", dns=dns({"aamio.no": "new", "aamio.pl": "new", "aamio.la": "new"}), matching=2)
invalid("the guide's own domain with other keys", "dns_mismatch", dns=dns({"aamio.at": "new"}), matching=4)
case("the guide's own domain with none", "unavailable", "dns_unavailable", dns=dns({"aamio.at": "gone"}), matching=4)
case("the guide's own domain with no answer", "unavailable", "dns_unavailable", dns=dns({"aamio.at": "silent"}), matching=4)
case("no answer from any", "unavailable", "dns_unavailable", dns=dns({domain: "silent" for domain in DOMAINS}), matching=0)
case("no record at any, as by a name server that knows its own network alone", "unavailable", "dns_unavailable",
     dns=dns({domain: "gone" for domain in DOMAINS}), matching=0)
case("two domains, and three that do not answer", "unavailable", "dns_unavailable", dns=dns({domain: "silent" for domain in DOMAINS[2:]}), matching=2)
case("two domains, two with none and one with other keys", "unavailable", "dns_unavailable",
     dns=dns({"aamio.no": "gone", "aamio.pl": "new", "aamio.la": "gone"}), matching=2)
for name, state in (("does not answer", "silent"), ("has none", "gone")):
    invalid("one domain, three with other keys and one that %s: not three either way" % name, "dns_mismatch",
            dns=dns({"aamio.no": "new", "aamio.pl": "new", "aamio.org": "new", "aamio.la": state}), matching=1)
AT_NAME = "_aamio-sign.aamio.at"
for name, record, value in (("a second record beside the right one", "k2." + AT_NAME, RECORDS["k2." + AT_NAME] + ["v=aamio1; pk=" + KEYS["k1"]]),
                            ("the right record twice", "k2." + AT_NAME, RECORDS["k2." + AT_NAME] * 2),
                            ("one signature enough", AT_NAME, [RECORDS[AT_NAME][0].replace("threshold=2", "threshold=1")]),
                            ("two keys in each other's place", "k3." + AT_NAME, RECORDS["k1." + AT_NAME]),
                            ("a space more", "k1." + AT_NAME, [RECORDS["k1." + AT_NAME][0] + " "])):
    invalid("dns: " + name, "dns_mismatch", dns={record: value}, matching=4)

# The link and the proof.
for name, text in {
    "with spaces": link().replace(",", ", "),
    "with no line end": link()[:-1],
    "with a line more": link() + "\n",
    "in another order": '{"proof_id":"%s","nonce":"%s"}\n' % (PROOF, NONCE),
    "with a short nonce": link(nonce=NONCE[:-1]),
    "with a letter a proof id has not": link(proof=PROOF[:-1] + "i"),
    "to a host of its own": link(proof="example.com/" + PROOF[12:]),
}.items():
    invalid("link: " + name, "guide_malformed", {LINK: text})


def changed(name, value, inside=None):
    def change(record):
        (record if inside is None else record[inside])[name] = value
    return proof(BASE[SIGNED], change=change)


def without(name, inside=None):
    return proof(BASE[SIGNED], change=lambda record: (record if inside is None else record[inside]).pop(name))


resigned = proof(BASE[SIGNED])
resigned["anchor"]["block_time"] = when(AT + 200)
unsigned = proof(BASE[SIGNED])
del unsigned["service_signature"]
for name, record in {
    "for other signatures": proof(BASE[SIGNED] + " "),
    "with another id": changed("proof_id", "7" + "0" * 25),
    "not final yet": proof(BASE[SIGNED], status="confirmed"),
    "on a network for tests": proof(BASE[SIGNED], network="devnet"),
    "on another chain": proof(BASE[SIGNED], provider="other"),
    "with a memo about something else": proof(BASE[SIGNED], memo="verifyum:v2:id=%s;alg=sha256;commitment=%s" % (PROOF, "0" * 64)),
    "in a third version": changed("version", 3),
    "in a version written as text": changed("version", "2"),
    "with a field nobody knows": changed("revoked", True),
    "with a field nobody knows in its anchor": changed("replaced_by", "x", "anchor"),
    "without a field": without("submitted_at"),
    "without its anchor": changed("anchor", None),
    "with a list where a number goes": changed("slot", [1], "anchor"),
    "with yes where a number goes": changed("slot", True, "anchor"),
    "with a number and a half": changed("slot", 1.5, "anchor"),
    "with a number past those that every JSON reader has": changed("slot", 2 ** 60, "anchor"),
    "with no time": proof(BASE[SIGNED], at=None),
    "with a time of another form": proof(BASE[SIGNED], at="2027-01-15 08:02:17"),
    "with a day that is none": proof(BASE[SIGNED], at="2027-02-30T08:02:17Z"),
    "a second before the guide was signed": proof(BASE[SIGNED], at=AT - 1),
    "a second past the 300": proof(BASE[SIGNED], at=AT + 301),
    "with its time changed afterwards": resigned,
    "signed by another service": proof(BASE[SIGNED], by=OTHER_SERVICE),
    "signed by nobody": unsigned,
}.items():
    invalid("proof: " + name, "proof_invalid", {PROOF_AT: compact(record)})
case("the proof with a number in another spelling, which is the same number", files={PROOF_AT: BASE[PROOF_AT].replace('"slot":400000000', '"slot":4E+8')})
stranger = proof(BASE[SIGNED], by=OTHER_SERVICE)
stranger["service_signature"]["key_id"] = "test-0"
invalid("proof: signed by the service's key for tests", "proof_invalid", {PROOF_AT: compact(stranger)})
for name, text in {"revoked": registry(status="revoked"), "gone": compact({"keys": []}), "another now": registry(public_key=b64(raw(OTHER_SERVICE))),
                   "of a wrong length": registry(public_key="AAAA"), "no list": compact({"keys": "test-1"})}.items():
    invalid("the service's key: " + name, "proof_invalid", {REGISTRY: text})
for name, files in {"no proof there": {PROOF_AT: None}, "no list of the service's keys": {REGISTRY: None}, "a page instead of the proof": {PROOF_AT: "<html>"},
                    "a list instead of the proof": {PROOF_AT: "[]"}, "null instead of the list of keys": {REGISTRY: "null"},
                    "a proof with NaN in it": {PROOF_AT: BASE[PROOF_AT].replace("400000000", "NaN")},
                    "a list of keys with NaN in it": {REGISTRY: registry()[:-1] + ',"n":NaN}'}}.items():
    case("verifyum: " + name, "unavailable", "proof_unavailable", files)

# What is not there.
for url in (GUIDE, SIGNED, LINK):
    case("not there: " + url[len(ORIGIN):], "unavailable", "guide_unavailable", {url: None})
three = {path: "verified" for path in ("/llms.txt", "/llms.txt.jws", "/llms.txt.jws.verifyum.json")}
API = ORIGIN + "/api.md"
invalid("a file it names, changed", "file_changed", {API: TEXTS["/api.md"] + " "}, all=True,
        expect_files={**three, "/llms-verify.md": "verified", "/api.md": "invalid", "/llms-full.txt": "verified"})
case("a file it names, not there", "unavailable", "file_unavailable", {API: None}, all=True,
     expect_files={**three, "/llms-verify.md": "verified", "/api.md": "unavailable", "/llms-full.txt": "verified"})
invalid("one changed and one not there", "file_changed", {API: None, ORIGIN + "/llms-full.txt": ""}, all=True,
        expect_files={**three, "/llms-verify.md": "verified", "/api.md": "unavailable", "/llms-full.txt": "invalid"})
case("a file it names, changed, and not asked for", files={API: TEXTS["/api.md"] + " "}, expect_files=three)
for name, files in {
    "one of them not named": names(PATHS[:2]),
    "one named twice": names() + names(PATHS[1:2]),
    "in another order": names(PATHS[::-1]),
    "a file it may not name": names(PATHS[:2]) + [names(PATHS[2:])[0].replace("/llms-full.txt", "/install.sh")],
    "a digest in capitals": [names()[0].replace(names()[0][20:84], names()[0][20:84].upper())] + names()[1:],
    "a second one a few spaces in": names() + ["  " + names()[1].lower()],
}.items():
    invalid("files: " + name, "files_unclear", package(guide(files=files)), all=True, expect_files=three)
    case("files, not asked for: " + name, files=package(guide(files=files)), expect_files=three)


def multiple(times, point):
    total = (0, 1, 1)
    for bit in bin(times)[2:]:
        total = points._double(total)
        if bit == "1":
            total = points._add(total, point)
    return total


def encoded(point):
    x, y = (value * pow(point[2], -1, points._P) % points._P for value in point[:2])
    return (y | (x & 1) << 455).to_bytes(57, "little")


def odd_signatures():
    """Signatures and keys at the edges, each with whether it is of small order in itself."""
    def challenge(*parts):
        return int.from_bytes(hashlib.shake_256(b"SigEd448\0\0" + b"".join(parts)).digest(114), "little") % points._ORDER

    message = b"aamio"
    scalar, nonce = (int.from_bytes(seed(words, 56), "little") % points._ORDER for words in ("an odd key", "an odd nonce"))
    small = {"nothing": (0, 1, 1), "order 2": (0, points._P - 1, 1), "order 4": (1, 0, 1)}
    key, first = multiple(scalar, points._BASE), multiple(nonce, points._BASE)
    for name, extra in small.items():
        for where in ("key", "first half"):
            a = encoded(points._add(key, extra)) if where == "key" else encoded(key)
            r = encoded(points._add(first, extra)) if where == "first half" else encoded(first)
            yield "%s added to the %s" % (name, where), False, a, message, r + ((nonce + challenge(r, a, message) * scalar) % points._ORDER).to_bytes(57, "little")
        a, r = encoded(key), encoded(extra)
        yield "a first half that is %s" % name, True, a, message, r + (challenge(r, a, message) * scalar % points._ORDER).to_bytes(57, "little")
        yield "a key that is %s" % name, True, encoded(extra), message, encoded(first) + nonce.to_bytes(57, "little")
        yield "a key and a first half that are %s" % name, True, encoded(extra), message, encoded(extra) + bytes(57)
    a, r = encoded(key), encoded(first)
    s = (nonce + challenge(r, a, message) * scalar) % points._ORDER
    yield "the scalar with the order added", False, a, message, r + (s + points._ORDER).to_bytes(57, "little")
    yield "the last byte not zero", False, a, message, r + s.to_bytes(57, "little")[:-1] + b"\x80"
    yield "a first half past the field", False, a, message, (points._P + 1).to_bytes(57, "little") + s.to_bytes(57, "little")
    yield "a key past the field", False, (points._P + 1).to_bytes(57, "little"), message, r + s.to_bytes(57, "little")
    yield "a key that is no point", False, (2).to_bytes(57, "little"), message, r + s.to_bytes(57, "little")
    yield "a key of zero with a sign", False, (1 | 1 << 455).to_bytes(57, "little"), message, r + s.to_bytes(57, "little")
    yield "the sign of the first half changed", False, a, message, r[:-1] + bytes([r[-1] ^ 0x80]) + s.to_bytes(57, "little")
    yield "another message", False, a, message + b".", r + s.to_bytes(57, "little")
    yield "a byte short", False, a, message, (r + s.to_bytes(57, "little"))[:-1]
    yield "a byte long", False, a, message, r + s.to_bytes(57, "little") + b"\0"
    yield "no signature", False, a, message, b""


def judged(key, message, signature):
    try:
        Ed448PublicKey.from_public_bytes(key).verify(signature, message)
        return True
    except (InvalidSignature, ValueError):
        return False


signatures = [{"name": "RFC 8032, " + name, "key": key, "message": message, "signature": signature,
               "valid": judged(*(bytes.fromhex(value) for value in (key, message, signature)))} for name, key, message, signature in RFC]
signatures += [{"name": name, "key": key.hex(), "message": message.hex(), "signature": signature.hex(), "valid": not small and judged(key, message, signature)}
               for name, small, key, message, signature in odd_signatures()]
assert [row["valid"] for row in signatures[:len(RFC)]] == ["context" not in row["name"] for row in signatures[:len(RFC)]]
assert len({case["name"] for case in CASES}) == len(CASES)

if __name__ == "__main__":
    whole = json.dumps({"about": "Made by tests/make_guide_vectors.py in aamio-python. Every key and guide past released is made up.",
                        "released": RELEASED, "keys": KEYS, "newest": [5, "0" * 64], "clock": AT + 3600, "files": BASE, "dns": RECORDS, "cases": CASES, "signatures": signatures},
                       ensure_ascii=False, indent=1) + "\n"
    for target in sys.argv[1:] or [str(HERE.parent / "testdata" / "guide_vectors.json")]:
        Path(target).write_bytes(whole.encode("utf-8"))
    print("%d cases and %d signatures, %d bytes" % (len(CASES), len(signatures), len(whole.encode("utf-8"))))

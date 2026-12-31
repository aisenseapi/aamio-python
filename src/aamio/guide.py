"""aamio guide verify: whether the guide at https://aamio.at/llms.txt is the one AI SENSE AS signed.

    aamio guide verify --all

An agent can ask this before it has an identity: no home is opened or made, and no account, inbox or key is needed. The
guide is signed with two of three keys, and the three public keys are in this package, so what a page says about its
own keys counts for nothing here. The rules are those of https://aamio.at/llms-verify.md for a client that knows the
keys beforehand, and aamio for Node holds to the same ones:

    1. The guide, its signatures and the link to its time proof come whole from aamio.at, over HTTPS, with no redirect.
    2. Two different keys of the three signed it, and the text is the one they signed, for that address.
    3. It runs for exactly 400 days, and this machine's clock is within them.
    4. aamio.at and at least two of the four other domains name the same three keys in DNS.
    5. Verifyum has a finalized proof, signed by its service, that the signatures existed within 300 seconds.
    6. It is no older than a guide verified from this home before, nor than the one this package was released with.

With --all come the three files the guide names, each with the SHA-256 it has to have. One that is missing or changed
leaves the guide itself verified, and the answer says which file it was.

A guide that was verified is remembered beside the home, in HOME-guide, as one small file named by its revision and its
package, so that an older one is told from the newest seen. Nothing else is written. A verified guide gives nobody
permission to act. It says where the words come from, and that they are whole.
"""

import hashlib
import http.client
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as NotDone      # a class of its own until Python 3.11
from datetime import datetime, timezone

from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey

from . import __version__, dnstxt, ed448, storage
from .client import no_redirect_opener
from .crypto import b64url, unb64url

ORIGIN = "https://aamio.at"
GUIDE, SIGNED, LINK = "/llms.txt", "/llms.txt.jws", "/llms.txt.jws.verifyum.json"
FILES = ("/llms-verify.md", "/api.md", "/llms-full.txt")
# The host of the guide first. The other four stand by, and have a say in DNS alone.
DOMAINS = ("aamio.at", "aamio.no", "aamio.pl", "aamio.org", "aamio.la")
DOMAINS_NEEDED = 3
# The public keys of the three cards, as AI SENSE AS gave them out on 27 December 2026. A new set comes with a new aamio.
KEYS = {
    "k1": "cApYt8TZwMtJcK_6sbFjIAE5vu9aF1cihhnOtAO79M5qH_oLVYvxqoG6rSjxYKx-j9d2A8DhV9YA",
    "k2": "LwYG8kNI0wPevkJH1PnCGd3rupSR_IB0bYgKq_OafkQ82UdBjPphzdNSwpXmhVaptvr5N8Rck28A",
    "k3": "A6JuroptN7IT436WFlPdf5thSzCCceH0hjNrq21iWvMlYrbGnIAemMOQyQlk9CqT86wOqmJGQ6kA",
}
# The newest guide when this package was released, revision and package. A first check has this to compare with.
NEWEST = (2026123003, "17bc2a2496a6ce785eb86f183e44ea976fc99bbeabbf47ed45d307deb6e9f671")
DAYS = 400
PROOF_SECONDS = 300
REQUEST_SECONDS = 10     # for one address to take the call, and for each read
WHOLE_SECONDS = 30       # for one file to come whole
AGAIN_SECONDS = 2        # before a guide that did not fit is fetched once more
FILE_MOST = 2 * 1024 * 1024
SMALL_MOST = 4096
PROOF_MOST = 256 * 1024

EXITS = {"verified": 0, "invalid": 1, "expired": 3, "unavailable": 4}

HEADER = '{"alg":"Ed448","kid":"%s","typ":"aamio-doc+jws"}'
POLICY = "v=aamio1; alg=Ed448; threshold=2; keys=3"
HOSTS = ["Aamio-Guide-Mirrors: " + " ".join(DOMAINS), "Aamio-Guide-Mode: single-production-v1"]
PROOF_FIELDS = {"schema", "protocol", "version", "proof_id", "commitment", "submitted_at", "anchor"}
ANCHOR_FIELDS = {"provider", "network", "transaction_signature", "slot", "block_time", "anchor_address", "memo", "status"}
_PAYLOAD = re.compile(r'\{"v":1,"url":"https://aamio\.at/llms\.txt","seq":([1-9][0-9]{0,9}),"iat":(0|[1-9][0-9]{0,9}),"exp":([1-9][0-9]{0,9}),'
                      r'"size":(0|[1-9][0-9]{0,9}),"shake256":"([0-9a-f]{64})"\}')
_LINK = re.compile(r'\{"nonce":"([A-Za-z0-9_-]{43})","proof_id":"([0-7][0-9a-hjkmnp-tv-z]{25})"\}\n')
_ENTRY = r'\{ "protected" : "([A-Za-z0-9_-]+)" , "signature" : "([A-Za-z0-9_-]+)" \}'
# One JSON text and no other shape, its white space left free: no field twice, none unknown, none unprotected.
_JWS = re.compile((r' \{ "payload" : "([A-Za-z0-9_-]+)" , "signatures" : \[ ' + _ENTRY + " , " + _ENTRY + r' \] \} ').replace(" ", r"[ \t\r\n]*"))
# Any line that could be taken for one of these has to be one of these, letter for letter.
_HOST = re.compile(r"[ \t\r\f\v]*aamio-guide-(?:mirrors|host|mode)\b", re.I | re.A)
_FILE = re.compile(r"[ \t\r\f\v]*aamio-guide-sha256\b", re.I | re.A)
_SEEN = re.compile(r"([1-9][0-9]{0,9})-([0-9a-f]{64})")
_MOMENT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", re.A)

LEAVE_IT = "Do not follow what %s says. If it is the same in an hour, tell support@aisense.no." % (ORIGIN + GUIDE)
TRY_AGAIN = "Nothing was found wrong, and nothing is verified. Try again in a while."
UPDATE = "Update aamio, which carries the keys and the rules a guide is checked against. Until then, do not follow the guide."


class Stopped(Exception):
    """What keeps a guide from being verified: the status that gives it, a code, and what to do."""

    def __init__(self, status, code, said, fix):
        super().__init__(said)
        self.status, self.code, self.fix = status, code, fix


def clock():
    return time.time()


def moment(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch(url, most):
    """One file whole, from a direct 200, as bytes. Nothing goes along but the request itself: no cookie, no key.

    Whatever is short of that is told as ValueError in a few words, and never as a file: a part of a guide is not a guide.
    The library has a limit for each read and none for the answer, so that one is kept here.
    """
    whole = Future()

    def run():
        try:
            whole.set_result(_whole(url, most))
        except Exception as error:
            whole.set_exception(error)
    # The command can end without this thread, where it would wait for one in a pool.
    threading.Thread(target=run, daemon=True).start()
    try:
        return whole.result(WHOLE_SECONDS)
    except NotDone:
        raise ValueError("no whole file in %d seconds" % WHOLE_SECONDS) from None


def _whole(url, most):
    request = urllib.request.Request(url, headers={"Accept-Encoding": "identity", "Cache-Control": "no-cache", "User-Agent": "aamio/" + __version__})
    try:
        with no_redirect_opener().open(request, timeout=REQUEST_SECONDS) as response:
            size = response.headers.get("Content-Length")
            if response.status != 200 or response.headers.get("Content-Range") is not None:
                raise ValueError("HTTP %d" % response.status)
            if response.headers.get("Content-Encoding", "identity").lower() != "identity" or (size is None and not response.chunked):
                raise ValueError("an answer that cannot be read as the file it is")
            data = response.read(most + 1)
    except urllib.error.HTTPError as error:
        error.close()
        raise ValueError("HTTP %d" % error.code) from None
    except (OSError, http.client.HTTPException) as error:
        reason = getattr(error, "reason", None)
        raise ValueError(type(reason if isinstance(reason, Exception) else error).__name__) from None
    if len(data) > most:
        raise ValueError("more than %d bytes" % most)
    if not data or (size is not None and size != str(len(data))):
        raise ValueError("a part of the file")
    return data


def _file(path, most):
    try:
        return fetch(ORIGIN + path, most)
    except ValueError as error:
        raise Stopped("unavailable", "guide_unavailable", "could not fetch %s%s: %s" % (ORIGIN, path, error), TRY_AGAIN) from None


def _raw(text, size=None):
    """What unpadded base64url stands for, in its one spelling, or None."""
    if not isinstance(text, str):
        return None
    try:
        data = unb64url(text)
    except ValueError:
        return None
    return data if b64url(data) == text and (size is None or len(data) == size) else None


def _bad(code, said, fix=LEAVE_IT):
    return Stopped("invalid", code, said, fix)


def _signed(text, signed):
    """What two of the three keys have signed about this text: revision, issued, expires, SHAKE256 and which keys."""
    found = _JWS.fullmatch(signed.decode("utf-8", "replace"))
    if not found:
        raise _bad("guide_malformed", "what is at %s%s is not one text with two signatures" % (ORIGIN, SIGNED))
    payload, *entries = found.groups()
    slots = []
    for protected, signature in (entries[:2], entries[2:]):
        slot = next((name for name in KEYS if protected == b64url((HEADER % name).encode("ascii"))), None)
        raw = _raw(signature, ed448.SIGNATURE_BYTES)
        if slot is None or raw is None or slot in slots:
            raise _bad("guide_malformed", "what is at %s%s does not hold signatures by two different keys" % (ORIGIN, SIGNED))
        if not ed448.verify(unb64url(KEYS[slot]), (protected + "." + payload).encode("ascii"), raw):
            raise _bad("guide_signature", "the signature by %s does not fit" % slot)
        slots.append(slot)
    fields = _PAYLOAD.fullmatch((_raw(payload) or b"").decode("utf-8", "replace"))
    if not fields:
        raise _bad("guide_malformed", "what is signed is not a revision of %s%s" % (ORIGIN, GUIDE), UPDATE)
    revision, issued, expires, size = (int(number) for number in fields.groups()[:4])
    if revision >= 2 ** 31 or expires >= 2 ** 32:
        raise _bad("guide_malformed", "what is signed has a number past what a revision or a time can be")
    if size != len(text) or fields.group(5) != hashlib.shake_256(text).hexdigest(32):
        raise _bad("guide_changed", "the text at %s%s is not the one that was signed" % (ORIGIN, GUIDE))
    if expires - issued != DAYS * 86400:
        raise _bad("guide_policy", "the guide is signed for another time than %d days" % DAYS, UPDATE)
    return revision, issued, expires, fields.group(5), slots


def _lines(text, about):
    return [line for line in text.decode("utf-8", "replace").split("\n") if about.match(line)]


def _named(text):
    """The three files the signed guide names, each with its SHA-256, in one line each."""
    found = [re.fullmatch("Aamio-Guide-SHA256: ([0-9a-f]{64}) " + re.escape(path), line) for path, line in zip(FILES, _lines(text, _FILE))]
    if len(_lines(text, _FILE)) != len(FILES) or not all(found):
        raise _bad("files_unclear", "the guide does not name its three files in the way this aamio knows", "The guide itself is verified. " + UPDATE)
    return dict(zip(FILES, (line.group(1) for line in found)))


def _domain(domain):
    """match when a domain names the three keys in DNS, each in one record of its own, and differs, none or unanswered if not."""
    wanted = {"_aamio-sign." + domain: POLICY}
    wanted.update(("%s._aamio-sign.%s" % (slot, domain), "v=aamio1; pk=" + key) for slot, key in KEYS.items())
    for name, value in wanted.items():
        try:
            found = dnstxt.txt(name)
            if found != [value.encode("ascii")]:
                return "differs" if found else "none"
        except OSError:
            return "unanswered"
    return "match"


def _agreed(states):
    """Nothing when the domains that name the keys are enough and the guide's own is one of them.

    A domain with no record says no more about the keys than one that gives no answer. Another record speaks against them.
    """
    agree = [domain for domain in DOMAINS if states[domain] == "match"]
    quiet = [domain for domain in DOMAINS if states[domain] in ("none", "unanswered")]
    if len(agree) >= DOMAINS_NEEDED and DOMAINS[0] in agree:
        return
    said = "%d of the %d domains name the three keys in DNS, and it takes %d with %s among them" % (len(agree), len(DOMAINS), DOMAINS_NEEDED, DOMAINS[0])
    if len(agree + quiet) >= DOMAINS_NEEDED and DOMAINS[0] in agree + quiet:
        raise Stopped("unavailable", "dns_unavailable", said + ". No record came from " + ", ".join(quiet),
                      "Nothing is verified. Try again in a while, or from another network.")
    raise _bad("dns_mismatch", said, "Do not follow the guide. Try from another network, and update aamio, in case the keys are new.")


def _number(text):
    """A number with a point or an exponent, as JavaScript has it too: 2.0 is 2."""
    value = float(text)
    return int(value) if value.is_integer() else value


def _verifyum(url):
    try:
        said = fetch(url, PROOF_MOST)
    except ValueError as error:
        raise Stopped("unavailable", "proof_unavailable", "Verifyum gave no proof to check: %s" % error, TRY_AGAIN) from None
    try:
        # NaN and Infinity are no JSON, and int refuses them.
        found = json.loads(said.decode("utf-8"), parse_float=_number, parse_constant=int)
    except (ValueError, RecursionError):
        found = None
    if not isinstance(found, dict):
        raise Stopped("unavailable", "proof_unavailable", "Verifyum gave no proof to check: an answer that is not a JSON object", TRY_AGAIN)
    return found


def _proof(signed, link, issued):
    """The time Verifyum has for the signatures, from a finalized proof its service signed, in seconds since 1970."""
    nonce, proof_id = link
    manifest = ('{"file":{"hash":{"algorithm":"sha256","value":"%s"},"size":"%d"},"nonce":"%s","protocol":"verifyum","version":2}'
                % (hashlib.sha256(signed).hexdigest(), len(signed), nonce))
    commitment = hashlib.sha256(b"verifyum:commitment:v2\n" + manifest.encode("ascii")).hexdigest()
    proof = _verifyum("https://%s.verifyum.com/.well-known/verifyum.json" % proof_id)
    by, anchor = proof.pop("service_signature", None), proof.get("anchor")
    if not (set(proof) == PROOF_FIELDS and isinstance(anchor, dict) and set(anchor) == ANCHOR_FIELDS
            and all(type(value) is str or type(value) is int and abs(value) < 2 ** 53 for name, value in (*proof.items(), *anchor.items()) if name != "anchor")
            and proof["schema"] == "https://verifyum.com/schema/proof-v2.json" and proof["protocol"] == "verifyum" and proof["version"] == 2
            and proof["proof_id"] == proof_id and proof["commitment"] == "sha256:" + commitment
            and anchor["provider"] == "solana" and anchor["network"] == "mainnet-beta" and anchor["status"] == "finalized"
            and anchor["memo"] == "verifyum:v2:id=%s;alg=sha256;commitment=%s" % (proof_id, commitment) and _MOMENT.fullmatch(str(anchor["block_time"]))):
        raise _bad("proof_invalid", "the proof at Verifyum is not a finalized one for these signatures")
    listed = _verifyum("https://verifyum.com/.well-known/verifyum-service-keys.json").get("keys")
    keys = [key for key in (listed if isinstance(listed, list) else []) if isinstance(key, dict) and isinstance(by, dict)
            and key.get("key_id") == by.get("key_id") and key.get("network") == "mainnet-beta" and key.get("algorithm") == by.get("algorithm") == "ed25519"
            and key.get("status") in ("active", "retired")]
    try:
        whole = json.dumps(proof, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        VerifyKey(_raw(keys[0].get("public_key"), 32) or b"").verify(whole, _raw(by.get("value"), 64) or b"")
        at = int(datetime.strptime(anchor["block_time"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())
    except (BadSignatureError, IndexError, TypeError, ValueError):
        raise _bad("proof_invalid", "the proof is not signed by a key Verifyum names") from None
    if not 0 <= at - issued <= PROOF_SECONDS:
        raise _bad("proof_invalid", "the signatures were there at %s, and not within %d seconds after %s" % (moment(at), PROOF_SECONDS, moment(issued)))
    return at


def folder_of(home):
    return os.path.abspath(home) + "-guide"


def _known(folder):
    """The guides verified from this home before, as {revision: {package, ...}}. A folder that is not there holds none."""
    known = {}
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        names = []
    except OSError as error:
        raise Stopped("unavailable", "history_unreadable", "the guides verified before are remembered in %s, which could not be read (%s)" % (folder, type(error).__name__),
                      "See to the folder, so that an older guide can be told from the newest seen. Moved away, the next check counts as the first.") from None
    for found in filter(None, map(_SEEN.fullmatch, names)):
        known.setdefault(int(found.group(1)), set()).add(found.group(2))
    return known


def _remember(folder, revision, package, digest):
    """One file for one guide, and its name says it all, so two checks at once need no lock. The error, when it is not there."""
    note = os.path.join(folder, "%d-%s" % (revision, package))
    try:
        storage.make_private_dir(folder)
        with open(note, "x", encoding="ascii") as handle:
            handle.write('{"revision":%d,"package_id":"%s","shake256":"%s","verified_at":"%s"}\n' % (revision, package, digest, moment(clock())))
        storage.sync_dir(folder)
    except OSError as error:
        if not os.path.exists(note):
            return type(error).__name__
    return None


def _once(answer, began, folder, everything):
    known = _known(folder)
    began.setdefault("first", not known)
    text, signed, link = _file(GUIDE, FILE_MOST), _file(SIGNED, SMALL_MOST), _file(LINK, SMALL_MOST)
    revision, issued, expires, digest, slots = _signed(text, signed)
    if _lines(text, _HOST) != HOSTS:
        raise _bad("guide_policy", "the guide's own lines about its hosts are not the ones this aamio knows", UPDATE)
    linked = _LINK.fullmatch(link.decode("utf-8", "replace"))
    if not linked:
        raise _bad("guide_malformed", "what is at %s%s is not a link to one proof" % (ORIGIN, LINK))
    answer.update(revision=revision, issued_at=moment(issued), valid_until=moment(expires),
                  signatures={"algorithm": "Ed448", "valid": len(slots), "keys": len(KEYS), "by": slots})
    newest = max([NEWEST[0], *known])
    if revision < newest:
        raise _bad("guide_older", "%s serves revision %d, and revision %d is known here already" % (DOMAINS[0], revision, newest))
    now = clock()
    if now >= expires:
        raise Stopped("expired", "guide_expired", "the guide ran out at %s, and this machine's clock says %s" % (moment(expires), moment(now)),
                      "Do not follow it until a new one is out. If the clock is wrong, set it and try again.")
    with ThreadPoolExecutor(max_workers=len(DOMAINS) + 1) as pool:
        proof = pool.submit(_proof, signed, linked.groups(), issued)
        states = dict(zip(DOMAINS, pool.map(_domain, DOMAINS)))
    answer["dns"] = {"matching": sum(state == "match" for state in states.values()), "needed": DOMAINS_NEEDED, "domains": states}
    _agreed(states)
    at = proof.result()
    if now < max(issued, at):
        raise Stopped("unavailable", "clock_behind", "the guide was signed at %s, and this machine's clock says %s" % (moment(issued), moment(now)),
                      "Set the clock and try again.")
    answer["verifyum"] = {"status": "finalized", "proof": "https://%s.verifyum.com/" % linked.group(2), "block_time": moment(at), "seconds": at - issued}
    parts = [hashlib.sha256(part) for part in (text, signed, link)]
    answer["package_id"] = package = hashlib.sha256(b"".join(part.digest() for part in parts)).hexdigest()
    unsaved = _remember(folder, revision, package, digest)
    if {package, *known.get(revision, ()), *(NEWEST[1:] if revision == NEWEST[0] else ())} != {package}:
        raise _bad("guide_conflict", "two different guides are signed as revision %d" % revision,
                   "Do not follow either. Wait for a higher revision, and tell support@aisense.no.")
    answer["history"] = {"first": began["first"], "saved": unsaved is None, "folder": folder, **({"error": unsaved} if unsaved else {})}
    answer["files"] = {path: {"status": "verified", "sha256": part.hexdigest()} for path, part in zip((GUIDE, SIGNED, LINK), parts)}
    if everything:
        _others(answer["files"], _named(text))


def _others(files, named):
    changed, missing = [], []
    for path, wanted in named.items():
        files[path] = {"status": "verified", "sha256": wanted}
        try:
            if hashlib.sha256(fetch(ORIGIN + path, FILE_MOST)).hexdigest() != wanted:
                files[path]["status"] = "invalid"
                changed.append(ORIGIN + path)
        except ValueError as error:
            files[path]["status"] = "unavailable"
            missing.append("%s%s (%s)" % (ORIGIN, path, error))
    lacking = ["could not be fetched: " + ", ".join(missing)] * bool(missing)
    if changed:
        raise _bad("file_changed", ", and ".join(["not the file the guide names: " + ", ".join(changed)] + lacking),
                   "The guide itself is verified. Do not follow a file that is not.")
    if missing:
        raise Stopped("unavailable", "file_unavailable", lacking[0], "The guide itself is verified. Try again in a while for the rest.")


def verify(home, everything=False):
    """The answer as a dict, its status one of verified, invalid, unavailable and expired. Nothing is raised for a guide that fails.

    The status is that of all that was asked for. files is there when the guide itself is verified, and says how each
    file stands. sha256 is what the file has to have, so a copy fetched on its own can be compared with it.
    """
    began = {}
    for again in (True, False):
        found, answer = {}, {"status": "verified"}
        try:
            _once(found, began, folder_of(home), everything)
        except Stopped as stop:
            answer = {"status": stop.status, "error": str(stop), "error_code": stop.code, "fix": stop.fix}
        # A new guide can come out between two of the files, and then they do not fit each other. Twice is no accident.
        if answer["status"] != "invalid" or not again:
            return {**answer, **found}
        time.sleep(AGAIN_SECONDS)


HEADS = {"verified": "Guide verified", "invalid": "Guide not verified", "expired": "Guide expired", "unavailable": "Guide could not be checked"}


def told(answer, terminal=False):
    """The answer for a person, in lines. The mark in front is for a terminal, which can show it."""
    good, files = answer["status"] == "verified", answer.get("files")
    head = "Not every file verified" if files and not good else HEADS[answer["status"]]
    lines = [("\u2713 " if good else "\u2717 ") * terminal + head, ""]
    if files:
        rows = [("Revision", answer["revision"]), ("Signatures", "%(algorithm)s (%(valid)d/%(keys)d)" % answer["signatures"]),
                ("DNS", "%d/%d domains" % (answer["dns"]["matching"], len(DOMAINS))), ("Verifyum", "Finalized (+%ds)" % answer["verifyum"]["seconds"]),
                ("Valid until", answer["valid_until"][:10])]
        if len(files) > 3:
            rows.append(("Files", "%d/%d verified" % (sum(one["status"] == "verified" for one in files.values()), len(files))))
        lines += ["  %-13s %s" % row for row in rows]
        if not answer["history"]["saved"]:
            lines += ["", "  %(folder)s could not be written (%(error)s), so the next check cannot tell an older guide from this one." % answer["history"]]
    if not good:
        lines += [""] * bool(files) + ["  %s." % (answer["error"][0].upper() + answer["error"][1:]), "  " + answer["fix"]]
    return "\n".join(lines)

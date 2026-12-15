"""The card a sound carries, and the rule that keeps every key out of the air.

    aamio:scope/k7rq2m4xw5tbz3yd6ena
    aamio:scope/k7rq2m4xw5tbz3yd6ena?n=rom-42&t=1794200000

The address is the write capability of a scope: whoever holds it can post into
the scope, and only whoever holds the key can read what was posted. It is no
secret in aamio, which is why it may go into the air. A key may not: a scope's
key and a thread's read key are 26 to 64 characters of a-z and 0-9, and a card
is made from exactly 20 characters of a-z and 2-7 and nothing else. n is a name
to keep the scope under, a hint the listener may take or leave, and t the Unix
time the card stops being good, so a recording played again later is turned
down. On a card alone t is not signed: whoever recorded the sound can read it,
change t and make a new sound, so it stops a recording played as it is, and a
new scope for each occasion is still what stops the rest. A signed card, at the
end, signs it.

A card this version does not read, with a parameter it does not know, is not
understood rather than read in part: a later card may name another service,
and must never be taken for one on this. The longest card is 80 bytes, of the
128 a sound can carry.

From 0.5.0 a card may say more, when the one who plays it asks:

    aamio:scope/k7rq2m4xw5tbz3yd6ena?n=rom-42&t=1794200000&v=lan,internet&k=KEY
    aamio:scope/k7rq2m4xw5tbz3yd6ena?t=1794200000&v=bt:00:00:5E:00:53:01&k=KEY

v is the media they prefer answers over, in order, at most three, each once:
internet, the scope over aamio.at as a card without v means, or the medium of
a transport as its manifest names it, as lan, bt or sound. A transport's
medium may carry where they are reached on it, as the transport says it
(contract 3, B3: here): the medium, a colon, and 1 to 64 characters of
letters, digits, dots, colons, underscores and dashes, as
bt:00:00:5E:00:53:01 or lan:192.168.2.22:47474. That is the transport's own
address, which a listener's core binds to with aamio transport bind NAME
TRANSPORT --address. Nothing here knows what a medium is: a transport made
tomorrow is carried the same way. k is their public key, 43 characters of
base64url, which a listener binds a transport to; a card that names a medium
other than internet carries it. A medium a listener has no transport for is
said rather than refused, so a card from a later earshot naming a medium this
one does not know is still read. Such a card is up to 128 bytes, and only
earshot 0.5.0 and newer reads it. A public key is public, and a scope's key or
a thread's read key never takes its place: k refuses their shape as the
address does. The same card goes in a QR code, and aamio-qrcast reads it.

A signed card, format 1, is such a card unchanged, with a proof beside it in a
sound of its own: aamio:card-proof/1/ and 86 characters of base64url, 105 bytes.
The proof is an Ed25519 signature by the key in the card's k over
aamio:card-proof/1, a zero byte and the card's bytes, so the address, n, t and
v are all signed, and a card changed in any byte no longer fits it. aamio scope
card makes one, for a scope made in that home, with its own key and routes.
check says what a card and a proof are: invalid_card, unverified when no proof
came with it, invalid_proof, expired, or verified. Verified says that whoever
holds the key on the card made this card. It does not say whose key that is:
the partner list or Domain Keys says that. Anyone can play a copy until t, and
a card played without its proof reads as unverified, as every card did before.
The proof plays after the card in the band above the card's, so a listener
that knows no proof hears the card in the card's band as before.
"""

import base64
import re

from nacl.exceptions import CryptoError
from nacl.signing import VerifyKey

PREFIX = "aamio:scope/"
ADDRESS = re.compile(r"[a-z2-7]{20}")
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")
# A scope key or a thread's read key, as aamio makes them.
KEY_SHAPED = re.compile(r"[a-z0-9]{26,64}")
# Unix seconds, as a card carries them: nine to eleven digits.
EXPIRY = re.compile(r"[0-9]{9,11}")
# The clocks of two machines in a room may differ: a card heard is turned down this long after its time, whether it was
# read from a recording or as it arrived.
SKEW = 120
MAX_BYTES = 128
# The media a card may ask answers over: internet, or a transport's medium as its manifest names it, each alone or with
# where it is reached, as the transport says it: medium:address.
MEDIUM = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
ENTRY = re.compile(r"([a-z0-9][a-z0-9_-]{0,31})(?::([A-Za-z0-9._:-]{1,64}))?")
INTERNET = "internet"
VIA_MOST = 3
# A public key as aamio prints it: 32 bytes of Ed25519 in base64url without padding.
PUBLIC_KEY = re.compile(r"[A-Za-z0-9_-]{43}")
# A signed card, format 1: the start every proof has, the one of format 1, its length, and what the key signs.
PROOF_KIND = "aamio:card-proof/"
PROOF_PREFIX = PROOF_KIND + "1/"
PROOF_BYTES = 105
SIGNING_INPUT = b"aamio:card-proof/1\x00"
SIGNATURE = re.compile(r"[A-Za-z0-9_-]{86}")
PRINTABLE = re.compile(r"[ -~]+")
VIA_FIX = ("via is the media you prefer answers over, in order, at most three and each once: internet, the scope over aamio.at, "
           "or the medium of a transport, as lan or bt, alone or with where you are reached on it as aamio transport here shows it, "
           "as bt:00:00:5E:00:53:01. As text they are separated by commas, as bt:00:00:5E:00:53:01,internet.")
KEY_FIX = ("key is your public key, the 43 characters aamio whoami shows as key. A card that names a medium other than internet "
           "carries it, and everyone within earshot hears it.")


def medium_of(entry):
    """The medium of a via entry: bt for bt:00:00:5E:00:53:01, internet for internet."""
    return entry.split(":", 1)[0]


class Refused(Exception):
    """Input refused here, before anything was sent anywhere."""

    def __init__(self, reason, fix):
        super().__init__(fix)
        self.reason = reason
        self.fix = fix


class NotUnderstood(Exception):
    """Something heard that is not a card this version reads."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def check_address(address):
    if isinstance(address, str) and ADDRESS.fullmatch(address):
        return address
    if isinstance(address, str) and KEY_SHAPED.fullmatch(address):
        raise Refused("a_key_not_an_address", "That has the shape of a key, and a key never goes into the air: anyone who recorded the sound could read with it. Give the scope's write address, the 20 characters aamio scope list shows (aamio_scopes over MCP).")
    raise Refused("not_a_write_address", "Give the write address of a scope: exactly 20 characters of a-z and 2-7, as aamio scope list shows it (aamio_scopes over MCP). With no scope for the room yet, make one first with aamio scope new NAME (aamio_scope_new).")


def check_name(name):
    if name is None or name == "":
        return None
    if isinstance(name, str) and NAME.fullmatch(name):
        return name
    raise Refused("invalid_name", "The name is a hint the listeners may keep the scope under: 1 to 32 letters, digits, dots, underscores and dashes, starting with a letter or a digit. It can be left out.")


def _media(via):
    """The entries in a v, each a medium or medium:address, or None when the text is not one: at most VIA_MOST, each medium
    once, and internet never with an address."""
    entries = via.split(",")
    if len(entries) > VIA_MOST or any(ENTRY.fullmatch(entry) is None for entry in entries):
        return None
    media = [medium_of(entry) for entry in entries]
    if len(set(media)) != len(media) or any(entry != INTERNET and medium_of(entry) == INTERNET for entry in entries):
        return None
    return entries


def check_via(via):
    """The entries a card asks answers over, or None. internet alone is what a card without v says, so it adds nothing."""
    if via is None or via == "" or via == []:
        return None
    if isinstance(via, list) and all(isinstance(entry, str) for entry in via):
        via = ",".join(via)
    entries = _media(via) if isinstance(via, str) else None
    if entries is None:
        raise Refused("invalid_via", VIA_FIX)
    return None if entries == [INTERNET] else entries


def _public(key):
    """Whether key is a public key as aamio prints it, and not a secret of the shape a card refuses."""
    if not isinstance(key, str) or PUBLIC_KEY.fullmatch(key) is None or KEY_SHAPED.fullmatch(key):
        return False
    raw = base64.urlsafe_b64decode(key + "=")
    return len(raw) == 32 and base64.urlsafe_b64encode(raw).decode().rstrip("=") == key


def check_key(key):
    if key is None or key == "":
        return None
    if isinstance(key, str) and KEY_SHAPED.fullmatch(key):
        raise Refused("a_key_not_a_public_key", "That has the shape of a scope's key or a thread's read key, and those never go into the air: anyone who recorded the sound could read with it. Give your public key, the 43 characters aamio whoami shows as key.")
    if not _public(key):
        raise Refused("invalid_key", KEY_FIX)
    return key


def make(address, name=None, expires=None, via=None, key=None):
    """The card for a scope's write address, good until expires (Unix seconds) when given, or Refused. via and key
    make the card of 0.5.0; without them it is the card earlier versions made."""
    address = check_address(address)
    name = check_name(name)
    media = check_via(via)
    key = check_key(key)
    parts = ["n=" + name] if name else []
    if expires is not None:
        if not isinstance(expires, int) or isinstance(expires, bool) or EXPIRY.fullmatch(str(expires)) is None:
            raise Refused("invalid_expiry", "The time a card stops being good is Unix seconds, nine to eleven digits.")
        parts.append("t=%d" % expires)
    if media is not None and key is None and any(medium_of(entry) != INTERNET for entry in media):
        raise Refused("key_needed", "A card that asks for answers over %s carries the public key a listener binds that medium to. %s"
                      % (", ".join(medium_of(entry) for entry in media if medium_of(entry) != INTERNET), KEY_FIX))
    if media is not None:
        parts.append("v=" + ",".join(media))
    if key is not None:
        parts.append("k=" + key)
    text = PREFIX + address + ("?" + "&".join(parts) if parts else "")
    size = len(text.encode("utf-8"))
    if size > MAX_BYTES:
        raise Refused("card_too_long", "The card would be %d bytes, and one sound carries %d: shorten the name or leave it out, or name fewer media. "
                      "Where a medium is reached takes room too: bt with its Bluetooth address is 18 bytes longer than bt alone." % (size, MAX_BYTES))
    return text


def read(text):
    """The card in what was heard, as {"kind": "scope", "address", "name", "expires_at"}, with "via" and "key" when it
    carries them, or NotUnderstood. via is the entries as the card has them: a medium, or medium:address."""
    if not isinstance(text, str) or not text.startswith(PREFIX):
        raise NotUnderstood("not_an_aamio_card")
    address, question, query = text[len(PREFIX):].partition("?")
    if ADDRESS.fullmatch(address) is None:
        raise NotUnderstood("not_a_write_address")
    found = {"n": None, "t": None, "v": None, "k": None}
    seen = set()
    if question:
        for part in query.split("&"):
            key, equals, value = part.partition("=")
            if key not in found or not equals or key in seen:
                raise NotUnderstood("not_this_version")
            seen.add(key)
            if key == "n" and NAME.fullmatch(value) is None:
                raise NotUnderstood("invalid_name")
            if key == "t" and EXPIRY.fullmatch(value) is None:
                raise NotUnderstood("invalid_expiry")
            if key == "v" and _media(value) is None:
                raise NotUnderstood("invalid_via")
            if key == "k" and not _public(value):
                raise NotUnderstood("invalid_key")
            found[key] = value
    heard = {"kind": "scope", "address": address, "name": found["n"], "expires_at": int(found["t"]) if found["t"] is not None else None}
    # A card without v and k reads as it always did, and one with them says them.
    if found["v"] is not None:
        heard["via"] = found["v"].split(",")
    if found["k"] is not None:
        heard["key"] = found["k"]
    return heard


def is_proof(text):
    """Whether what was heard is the proof of a card, as its start says, rather than a card or anything else."""
    return isinstance(text, str) and text.startswith(PROOF_KIND)


def signature(text, proof):
    """verified when proof is the signature over the card text by the key it carries, and invalid_proof otherwise.

    text is a card read takes. The rules are libsodium's, as PyNaCl verifies: the key canonical and not of small
    order, S below L, and R not of small order. Encodings that other libraries let through are in the vectors."""
    key = read(text).get("key")
    if key is None or not isinstance(proof, str) or len(proof) != PROOF_BYTES or not proof.startswith(PROOF_PREFIX):
        return "invalid_proof"
    encoded = proof[len(PROOF_PREFIX):]
    if SIGNATURE.fullmatch(encoded) is None:
        return "invalid_proof"
    raw = base64.urlsafe_b64decode(encoded + "==")
    if base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") != encoded:
        return "invalid_proof"
    try:
        VerifyKey(base64.urlsafe_b64decode(key + "=")).verify(SIGNING_INPUT + text.encode("ascii"), raw)
    except (CryptoError, ValueError, TypeError):
        return "invalid_proof"
    return "verified"


def check(text, proof, now):
    """What a card and the proof beside it are in format 1, the first that applies: invalid_card, unverified when proof
    is None, invalid_proof, expired when now is at or past t, or verified. The shared vectors hold every edition to it."""
    if not isinstance(text, str) or len(text) > MAX_BYTES or PRINTABLE.fullmatch(text) is None:
        return "invalid_card"
    try:
        found = read(text)
    except NotUnderstood:
        return "invalid_card"
    if proof is None:
        return "unverified"
    if signature(text, proof) != "verified":
        return "invalid_proof"
    if found["expires_at"] is not None and now >= found["expires_at"]:
        return "expired"
    return "verified"

"""Signed cards, format 1: the card of a scope made in this home, made here and signed with this home's key.

    aamio:scope/ADDRESS?n=NAME&t=EXPIRES&v=MEDIA&k=KEY
    aamio:card-proof/1/SIGNATURE

The card is the one aamio-earshot plays and aamio-qrcast shows, and both check the proof beside it. The core makes
the whole card from what this home holds: the scope's write address, this home's public key, and for each medium the
first address this machine's transport for it says it is reached at. A caller gives the scope's name, a name for the
card, how long it is good and the media alone. So no caller, a model over MCP among them, can have this key sign an
address, a key or a route that is not this home's own, and only a scope made here is signed: one added from elsewhere
may be read by whoever shared it. A signed card always has an end, since it can be copied and shown by anyone until
then.

The proof is an Ed25519 signature over aamio:card-proof/1, a zero byte and the card's bytes, written as 86 characters
of base64url after aamio:card-proof/1/: 105 bytes. No other signature aamio makes starts so. Those start aamio-v1,
aamio-presence-v1, aamio-board-v1, aamio-board-delete-v1, aamio-receipt-v1 or carry-v1's domain.
"""

import base64
import re

from nacl.exceptions import CryptoError
from nacl.signing import VerifyKey

PREFIX = "aamio:scope/"
PROOF_PREFIX = "aamio:card-proof/1/"
SIGNING_INPUT = "aamio:card-proof/1\x00"
MAX_BYTES = 128
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")
MEDIUM = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
ENTRY = re.compile(r"([a-z0-9][a-z0-9_-]{0,31})(?::([A-Za-z0-9._:-]{1,64}))?")
INTERNET = "internet"
VIA_MOST = 3
VALID_FOR_DEFAULT = 3600
VALID_FOR_MIN = 60
VALID_FOR_MAX = 86400


def medium_of(entry):
    return entry.split(":", 1)[0]


def text(address, key, expires, name=None, via=None):
    """The card's text, in the order aamio-earshot and aamio-qrcast make it: n, t, v and k. t has nine digits at least:
    every reader takes 9 to 11, and a machine with no clock that starts at 1970 makes a card that ends at a time of a few
    digits (a review of 13 December 2026)."""
    parts = (["n=" + name] if name else []) + ["t=%09d" % expires] + (["v=" + ",".join(via)] if via else []) + ["k=" + key]
    return PREFIX + address + "?" + "&".join(parts)


def proof(keys, card):
    """The proof of the card by keys: the prefix, and the signature over the signing input and the card."""
    return PROOF_PREFIX + keys.sign(SIGNING_INPUT + card)


def media(via):
    """The media a caller asked for, alone, each once and at most three, from a list or a text with commas, or None for
    none. internet alone is what a card without v says, so it adds nothing. A ValueError says what is wrong."""
    if via is None or via == "" or via == []:
        return None
    if isinstance(via, str):
        via = via.split(",")
    if not isinstance(via, list) or not via or len(via) > VIA_MOST or any(not isinstance(entry, str) for entry in via):
        raise ValueError("via is the media you prefer answers over, in order, at most three and each once")
    for entry in via:
        if ":" in entry:
            raise ValueError("give the media alone, as lan or bt: where this machine is reached on each comes from its own transports, never from a caller")
        if MEDIUM.fullmatch(entry) is None:
            raise ValueError("%s is no medium: a medium is 1 to 32 characters of a-z, 0-9, _ and -, as internet, lan or bt" % entry)
    if len(set(via)) != len(via):
        raise ValueError("each medium once")
    return None if via == [INTERNET] else list(via)


def routes(asked, media_here, here):
    """Each medium asked for, other than internet, given the first address this machine's transport for it says it is
    reached at, or alone when it gives none a card can carry. media_here and here are what the transports say, as an
    add-on that needs media and here gets them. A LookupError names a medium no enabled transport here carries."""
    ours = {item.get("medium") for item in media_here if isinstance(item, dict)}
    entries = []
    for medium in asked:
        if medium == INTERNET:
            entries.append(medium)
            continue
        if medium not in ours:
            raise LookupError(medium)
        address = next((address for item in here if isinstance(item, dict) and item.get("medium") == medium
                        for address in (item.get("here") if isinstance(item.get("here"), list) else [])
                        if isinstance(address, str) and ENTRY.fullmatch(address) and medium_of(address) == medium), None)
        entries.append(address or medium)
    return entries


# What follows reads a card somebody else made, for poke send --card. The rules are the ones aamio-earshot and
# aamio-qrcast read a card by, and the shared vectors in tests/card_vectors.json hold this module to them as well.
ADDRESS = re.compile(r"[a-z2-7]{20}")
# A scope key or a thread's read key, as aamio makes them: never taken for a public key.
KEY_SHAPED = re.compile(r"[a-z0-9]{26,64}")
# Unix seconds, as a card carries them: nine to eleven digits.
EXPIRY = re.compile(r"[0-9]{9,11}")
# A public key as aamio prints it: 32 bytes of Ed25519 in base64url without padding.
PUBLIC_KEY = re.compile(r"[A-Za-z0-9_-]{43}")
PROOF_KIND = "aamio:card-proof/"
PROOF_BYTES = 105
SIGNATURE = re.compile(r"[A-Za-z0-9_-]{86}")
PRINTABLE = re.compile(r"[ -~]+")


class NotUnderstood(Exception):
    """A text that is not a card this version reads."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _entries(via):
    """The entries in a v, each a medium or medium:address, or None when the text is not one: at most VIA_MOST, each
    medium once, and internet never with an address."""
    entries = via.split(",")
    if len(entries) > VIA_MOST or any(ENTRY.fullmatch(entry) is None for entry in entries):
        return None
    found = [medium_of(entry) for entry in entries]
    if len(set(found)) != len(found) or any(entry != INTERNET and medium_of(entry) == INTERNET for entry in entries):
        return None
    return entries


def _public(key):
    """Whether key is a public key as aamio prints it, and not a secret of the shape a card refuses."""
    if not isinstance(key, str) or PUBLIC_KEY.fullmatch(key) is None or KEY_SHAPED.fullmatch(key):
        return False
    raw = base64.urlsafe_b64decode(key + "=")
    return len(raw) == 32 and base64.urlsafe_b64encode(raw).decode().rstrip("=") == key


def read(card):
    """The card in a text, as {"kind": "scope", "address", "name", "expires_at"}, with "via" and "key" when it carries
    them, or NotUnderstood. via is the entries as the card has them: a medium, or medium:address. A card with a
    parameter this version does not know is not understood rather than read in part."""
    if not isinstance(card, str) or not card.startswith(PREFIX):
        raise NotUnderstood("not_an_aamio_card")
    address, question, query = card[len(PREFIX):].partition("?")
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
            if key == "v" and _entries(value) is None:
                raise NotUnderstood("invalid_via")
            if key == "k" and not _public(value):
                raise NotUnderstood("invalid_key")
            found[key] = value
    held = {"kind": "scope", "address": address, "name": found["n"], "expires_at": int(found["t"]) if found["t"] is not None else None}
    if found["v"] is not None:
        held["via"] = found["v"].split(",")
    if found["k"] is not None:
        held["key"] = found["k"]
    return held


def is_proof(text):
    """Whether a text is the proof of a card, as its start says, rather than a card or anything else."""
    return isinstance(text, str) and text.startswith(PROOF_KIND)


def signature(card, given):
    """verified when given is the signature over the card's text by the key it carries, and invalid_proof otherwise.

    card is a text read takes. The rules are libsodium's, as PyNaCl verifies: the key canonical and not of small
    order, S below L, and R not of small order. Encodings that other libraries let through are in the vectors."""
    key = read(card).get("key")
    if key is None or not isinstance(given, str) or len(given) != PROOF_BYTES or not given.startswith(PROOF_PREFIX):
        return "invalid_proof"
    encoded = given[len(PROOF_PREFIX):]
    if SIGNATURE.fullmatch(encoded) is None:
        return "invalid_proof"
    raw = base64.urlsafe_b64decode(encoded + "==")
    if base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=") != encoded:
        return "invalid_proof"
    try:
        VerifyKey(base64.urlsafe_b64decode(key + "=")).verify(SIGNING_INPUT.encode("ascii") + card.encode("ascii"), raw)
    except (CryptoError, ValueError, TypeError):
        return "invalid_proof"
    return "verified"


def check(card, given, now):
    """What a card and the proof beside it are in format 1, the first that applies: invalid_card, unverified when given
    is None, invalid_proof, expired when now is at or past t, or verified. Verified says that whoever holds the key on
    the card made this card. It does not say whose key that is. now None leaves the end unjudged: a machine whose clock is
    not trusted leaves it to the machine that made the card."""
    if not isinstance(card, str) or len(card) > MAX_BYTES or PRINTABLE.fullmatch(card) is None:
        return "invalid_card"
    try:
        found = read(card)
    except NotUnderstood:
        return "invalid_card"
    if given is None:
        return "unverified"
    if signature(card, given) != "verified":
        return "invalid_proof"
    if now is not None and found["expires_at"] is not None and now >= found["expires_at"]:
        return "expired"
    return "verified"

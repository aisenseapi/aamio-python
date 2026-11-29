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

import re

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
    """The card's text, in the order aamio-earshot and aamio-qrcast make it: n, t, v and k."""
    parts = (["n=" + name] if name else []) + ["t=%d" % expires] + (["v=" + ",".join(via)] if via else []) + ["k=" + key]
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

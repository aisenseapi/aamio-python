"""This home's contact link, and the check of one someone gave: aamio contact show and aamio contact inspect.

A home with a key has a contact card that lasts as long as the key: the poke link https://poke.aamio.at/PREFIX#key=KEY,
KEY being its public key in base64url and PREFIX the first 8 hex characters of the SHA-256 of the key's 32 bytes, the
hash prefix aamio whoami shows. Whoever opens it on poke.aamio.at can send a poke, and aamio ask takes the same link. It
holds the public key and nothing else: no inbox, no address, nothing that reads or writes a message.

The rules are those of testdata/contact_vectors.json, which tools/contact-vectors.py in the service's repository makes,
and the other clients answer from the same file, so a link one of them makes or checks is made or checked alike by the
rest. Nothing here reads a file or the network: the command line reads the key file and standard input, the MCP server
hands over the runtime's own key and the argument it was given, and both give what they read to these functions.
"""

import base64
import hashlib
import re

from .client import DEFAULT_BOARD, DEFAULT_HOST
from .crypto import b64url
from .errors import CodedValueError

LINK = "https://poke.aamio.at/%s#key=%s"
# The forms aamio ask takes, and only whole: fullmatch, since $ would let a line end through after the key.
LINK_FORM = re.compile(r"https://poke\.aamio\.at/([0-9a-f]{8})#key=([A-Za-z0-9_-]{43})")
KEY_FORM = re.compile(r"[A-Za-z0-9_-]{43}")
# The most bytes inspect takes. A link is 78 and a key 43, and a reader that took any amount could be made to hold it.
LIMIT = 4096
SHOW_NOTE = "Anyone with this link can ask you to get in touch. It holds your public key and no inbox address, and lets nobody read or write your messages."
INSPECT_NOTE = "Well formed. That says nothing about who holds the key: compare the whole key with its owner."
# The encodings of the points of small order with the sign bit left out, the table tools/contact-vectors.py holds, so
# the 7 stand for 14. A table and not a library's check: libraries differ at the edges, and every client has to refuse
# the same keys. Nobody holds such a key, and anybody can sign for it.
SMALL_ORDER = frozenset((
    "0000000000000000000000000000000000000000000000000000000000000000",
    "0100000000000000000000000000000000000000000000000000000000000000",
    "26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc05",
    "c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a",
    "ecffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",
    "edffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",
    "eeffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff7f",
))

# The words of a refusal of inspect never repeat what it was given: that may be anything, from anybody, and the answer
# goes to a person or a model, who should not get it a second time as this program's own words.
NOT_UTF8 = "the contact is not UTF-8 text, so it is neither a contact link nor a key"
UNKNOWN = ("the contact is neither a whole contact link, https://poke.aamio.at/PREFIX#key=KEY, nor a key of 43 characters alone: "
           "nothing may stand before or after it but one line end")


def _prefix(raw):
    return hashlib.sha256(raw).hexdigest()[:8]


def _answer(raw, kind, note):
    key = b64url(raw)
    return {"kind": kind, "link": LINK % (_prefix(raw), key), "key": key, "hash_prefix": _prefix(raw), "note": note}


def check_public_service(host, board):
    """Refuses with public_service_only unless this runtime's service and board are the public ones.

    host and board are what the runtime goes by, an empty one taken as unset as the runtime takes it, and a slash at
    the end makes no other service. The link names the public board, through the window at poke.aamio.at, and a home
    on another service listens on that service's board: a poke sent with its link would be heard by nobody.
    """
    if (host or DEFAULT_HOST).rstrip("/") != DEFAULT_HOST or (board or DEFAULT_BOARD).rstrip("/") != DEFAULT_BOARD:
        raise CodedValueError("public_service_only", "the contact link names the public board, and this runtime uses another service, by --host, "
                                                     "AAMIO_HOST or AAMIO_BOARD: a poke sent with the link would go where this home does not listen")


def unreadable(where, why):
    return ("%s could not be read (%s), so no contact link was made from it. Repair the file: a new key in its place would be a new identity, "
            "which no partner knows" % (where, why))


def seed_of(text, where):
    """The seed in the text of a key file, or key_unreadable, by the rule of Runtime._keys_from, which every home is held to.

    where names the file in the words. Blanks around the seed are no matter, and nothing else is: an empty file is no
    key, and neither is a seed in capitals, since the runtime would not open the home with it either.
    """
    text = text.strip()
    if not text:
        raise CodedValueError("key_unreadable", unreadable(where, "it is empty"))
    if re.fullmatch(r"[0-9a-f]{64}", text) is None:
        raise CodedValueError("key_unreadable", unreadable(where, "not a 64 character hex seed"))
    return bytes.fromhex(text)


def card(public_raw):
    """What aamio contact show answers for the home whose public key, 32 bytes, this is."""
    return _answer(bytes(public_raw), "poke_link", SHOW_NOTE)


def inspect(data):
    """What aamio contact inspect answers for the bytes it was given, or the refusal, in the order the rules say.

    data is the bytes as they came: standard input, or over MCP the argument as UTF-8. A key is said wrong before a
    link's prefix is, since a prefix can only match a key there is.
    """
    if len(data) > LIMIT:
        raise CodedValueError("contact_too_long", "the contact is more than %d bytes, and a contact link or a key is far shorter" % LIMIT)
    try:
        text = bytes(data).decode("utf-8")
    except UnicodeDecodeError:
        raise CodedValueError("contact_unknown", NOT_UTF8) from None
    # The byte order marks at the start, which nobody sees: Windows PowerShell 5.1 sends one before what it pipes when its
    # window is set to UTF-8 and one more when $OutputEncoding is, and a file saved as UTF-8 with a mark begins with one.
    text = text.lstrip("\ufeff")
    # One line end, as echo, a file or a terminal leaves one, and no more: a second one is something after the contact.
    if text.endswith("\r\n"):
        text = text[:-2]
    elif text.endswith("\n"):
        text = text[:-1]
    if not text:
        raise CodedValueError("contact_empty", "the contact is empty: give one contact link or one key")
    found = LINK_FORM.fullmatch(text)
    if found is None and KEY_FORM.fullmatch(text) is None:
        raise CodedValueError("contact_unknown", UNKNOWN)
    key = found.group(2) if found else text
    # 43 characters hold 258 bits, and base64url decoders leave the last two out: only the spelling with both at zero
    # is this key, and the other three would be one key under four names.
    try:
        raw = base64.urlsafe_b64decode(key + "=")
    except ValueError:
        raw = b""
    if len(raw) != 32 or b64url(raw) != key:
        raise CodedValueError("contact_key_invalid", "the key is not 32 bytes written the one way base64url writes them, so it is no key")
    masked = bytearray(raw)
    masked[31] &= 0x7F
    if masked.hex() in SMALL_ORDER:
        raise CodedValueError("contact_key_nobody_holds", "the key is one of the points of small order, which nobody holds and anybody can sign for, "
                                                          "so it is nobody's contact")
    if found and found.group(1) != _prefix(raw):
        raise CodedValueError("contact_prefix_mismatch", "the link's prefix is not the first 8 hex characters of the SHA-256 of its key, "
                                                         "so the link was changed or is not whole")
    return _answer(raw, "poke_link" if found else "key", INSPECT_NOTE)

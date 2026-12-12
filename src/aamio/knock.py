"""A poke on the local network, format 1: a signed knock on a card, carried in one datagram.

    AK1
    {"v":1,"card":"aamio:scope/...","key":KEY,"reach":"lan:192.168.1.31:47474","title":...,"text":...,"made_at":...,"ttl":1800}
    SIGNATURE

The body is a JSON object with exactly the fields above: v, 1; card, the card knocked on, as text; key, the public key
of whoever knocks; reach, where that one is reached on the local network, as its aamio-lan says it; title and text,
the words; made_at, Unix seconds; ttl, the seconds the knock is good, 60 to 3600. The signature is Ed25519 by key over
aamio-knock-v1, a zero byte and the body's bytes as they were sent, 86 characters of base64url. It covers the bytes and
not a reading of them, so no runtime has to write JSON the way the others do. The id is the first 32 characters of the
SHA-256 of the key, a newline and the body, as a board post's id is. A datagram is at most 2048 bytes.

The body is read the same way in all three runtimes, each with the JSON reader it has: a number is whole when it has no
fraction, however it is written (1797000000, 1797000000.0 and 1.797e9 alike), made_at is 0 to 9999999999, of two
members with one name the last is read, a string with half of a UTF-16 surrogate pair in it is no knock, and a title or
a text is blank when it has nothing but spaces, tabs, carriage returns and line feeds.

What a knock is, is held by tests/knock_vectors.json, which aamio-js and aamio-php are tested against as well.
"""

import hashlib
import json
import re

from .crypto import is_key, verify

MAGIC = "AK1\n"
SIGNING_PREFIX = "aamio-knock-v1\x00"
MAX_BYTES = 2048
FIELDS = ("v", "card", "key", "reach", "title", "text", "made_at", "ttl")
TTL_MIN = 60
TTL_MAX = 3600
# The clocks of two machines on a network may differ: a knock made this far ahead of the reader's clock is still taken.
SKEW = 120
TTL_DEFAULT = 1800
# The latest made_at a knock has: ten digits of seconds, which every runtime holds exactly.
MADE_MOST = 9999999999
# What a blank title or text has nothing but: space, tab, carriage return and line feed, the same in every runtime.
BLANK = "".join(map(chr, (32, 9, 13, 10)))
TITLE_MOST = 120
TEXT_MOST = 1000
# A private, loopback or link-local IPv4 address with its port, as aamio-lan says where it is reached.
REACH = re.compile(r"lan:((?:0|[1-9][0-9]{0,2})(?:\.(?:0|[1-9][0-9]{0,2})){3}):(0|[1-9][0-9]{0,4})")
SIGNATURE = re.compile(r"[A-Za-z0-9_-]{86}")
# A key as every runtime writes one: 43 characters of base64url, never the standard alphabet a lenient reader also takes.
KEY = re.compile(r"[A-Za-z0-9_-]{43}")
LOCAL = (("10.0.0.0", 8), ("172.16.0.0", 12), ("192.168.0.0", 16), ("127.0.0.0", 8), ("169.254.0.0", 16))


class NotAKnock(ValueError):
    """A datagram that is not a knock this version takes, with the reason a program reads."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _number(address):
    numbers = [int(part) for part in address.split(".")]
    return None if any(number > 255 for number in numbers) else numbers[0] << 24 | numbers[1] << 16 | numbers[2] << 8 | numbers[3]


def _local(address):
    value = _number(address)
    return value is not None and any(value >> (32 - size) == _number(base) >> (32 - size) for base, size in LOCAL)


def _no_constant(name):
    raise NotAKnock("invalid_knock")


def _half_pair(text):
    """Whether a string holds half of a UTF-16 surrogate pair, which UTF-8 cannot carry."""
    return any(0xD800 <= ord(character) <= 0xDFFF for character in text)


def _whole(value):
    """value as a whole number, or None: a JSON number with no fraction however it is written, as every runtime reads one,
    and never a boolean."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def _times(made_at, ttl):
    made_at, ttl = _whole(made_at), _whole(ttl)
    if made_at is None or ttl is None or not 0 <= made_at <= MADE_MOST or not TTL_MIN <= ttl <= TTL_MAX:
        raise NotAKnock("invalid_time")
    return made_at, ttl


def reach_of(text):
    """text as a place on the local network, lan:IP:PORT with a private, loopback or link-local IPv4 address, or None."""
    found = REACH.fullmatch(text) if isinstance(text, str) else None
    if found is None or not _local(found.group(1)) or not 1 <= int(found.group(2)) <= 65535:
        return None
    return text


def _words(title, text):
    """The title and the text, each 1 to its most characters, counted as code points, and not blank."""
    if not isinstance(title, str) or not title.strip(BLANK) or len(title) > TITLE_MOST or _half_pair(title):
        raise NotAKnock("invalid_title")
    if not isinstance(text, str) or not text.strip(BLANK) or len(text) > TEXT_MOST or _half_pair(text):
        raise NotAKnock("invalid_text")


def make(keys, card, reach, title, text, made_at, ttl=TTL_DEFAULT):
    """The datagram of a knock by keys on card, as bytes."""
    _words(title, text)
    if reach_of(reach) is None:
        raise NotAKnock("invalid_reach")
    if not isinstance(card, str) or _half_pair(card):
        raise NotAKnock("invalid_knock")
    if type(made_at) is not int or type(ttl) is not int:
        raise NotAKnock("invalid_time")
    made_at, ttl = _times(made_at, ttl)
    body = json.dumps({"v": 1, "card": card, "key": keys.public, "reach": reach, "title": title, "text": text, "made_at": made_at, "ttl": ttl},
                      ensure_ascii=False, separators=(",", ":"))
    data = (MAGIC + body + "\n" + keys.sign(SIGNING_PREFIX + body)).encode("utf-8")
    if len(data) > MAX_BYTES:
        raise NotAKnock("too_large")
    return data


def read(data):
    """The knock in a datagram, checked: {"id", "key", "card", "reach", "title", "text", "made_at", "ttl", "expire_at"},
    or NotAKnock with the reason. Its signature is checked here, and nothing else about the card or the time."""
    if isinstance(data, str):
        # Text with half of a pair in it has no UTF-8, so it was never a datagram.
        if _half_pair(data):
            raise NotAKnock("invalid_knock")
        data = data.encode("utf-8")
    if not isinstance(data, bytes) or not data.startswith(MAGIC.encode("ascii")):
        raise NotAKnock("not_a_knock")
    if len(data) > MAX_BYTES:
        raise NotAKnock("too_large")
    try:
        rest = data[len(MAGIC):].decode("utf-8")
    except UnicodeDecodeError:
        raise NotAKnock("invalid_knock") from None
    body, newline, signature = rest.rpartition("\n")
    if not newline or "\n" in body or SIGNATURE.fullmatch(signature) is None:
        raise NotAKnock("invalid_knock")
    try:
        fields = json.loads(body, parse_constant=_no_constant)
    except NotAKnock:
        raise
    except ValueError:
        raise NotAKnock("invalid_knock") from None
    if not isinstance(fields, dict) or sorted(fields) != sorted(FIELDS) or _whole(fields["v"]) != 1:
        raise NotAKnock("invalid_knock")
    if any(isinstance(value, str) and _half_pair(value) for value in fields.values()):
        raise NotAKnock("invalid_knock")
    key = fields["key"]
    if not isinstance(key, str) or KEY.fullmatch(key) is None or not is_key(key) or not isinstance(fields["card"], str) or reach_of(fields["reach"]) is None:
        raise NotAKnock("invalid_knock")
    _words(fields["title"], fields["text"])
    made_at, ttl = _times(fields["made_at"], fields["ttl"])
    if not verify(key, SIGNING_PREFIX + body, signature):
        raise NotAKnock("bad_signature")
    return {"id": hashlib.sha256(("%s\n%s" % (key, body)).encode("utf-8")).hexdigest()[:32], "key": key, "card": fields["card"], "reach": fields["reach"],
            "title": fields["title"], "text": fields["text"], "made_at": made_at, "ttl": ttl, "expire_at": made_at + ttl}

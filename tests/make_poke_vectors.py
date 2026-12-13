"""Makes tests/poke_vectors.json from the reference in this repository: what a poke is, the contact object it is told
as, the key and the fingerprint of the one first answer, the signature a cursor belongs to, and the reading of a stream.

    python -B tests/make_poke_vectors.py [file to write]

Nothing here is the reference: every expected value comes from aamio.contact and aamio.pokes, read from src beside
this folder. tests/test_poke_vectors.py holds the reference to the file, and aamio-js and aamio-php are tested against
copies of it: test/poke_vectors.json and tests/poke_vectors.json there are this file byte for byte, so after a change
here the file is made again and copied to both.

The source is plain ASCII on purpose. A character outside ASCII in one of the cases is written as chr(its number), so
no line here holds a character an editor cannot show, a line separator or a byte order mark among them.
"""
import hashlib
import json
import sys
from pathlib import Path

checkout = Path(__file__).resolve().parent.parent
target = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else checkout / "tests" / "poke_vectors.json"
sys.path.insert(0, str(checkout / "src"))

from aamio import contact, pokes  # noqa: E402
from aamio.crypto import Keys, key_hash  # noqa: E402

OWN = Keys(bytes([1]) * 32)
SENDER = Keys(bytes([2]) * 32)
OTHER = Keys(bytes([3]) * 32)
OWN_PREFIX = OWN.hash[:8]
OWN_TAG = "poke." + OWN_PREFIX
SCOPE_A = "k7rq2m4xw5tbz3yd6ena"
SCOPE_B = "b2c3d4e5f6g7h2j3k4m5"
W_SENDER = "w7sender2inbox3addr4"
NOW = 1797000000
# As long as a key and no key: the space is no character of base64url.
NO_KEY = SENDER.public[:20] + " " + SENDER.public[21:]

# Text that libraries write differently when they are left to their defaults: quotes and backslashes, control
# characters, a slash, the characters HTML escapes, DEL, the two line separators, letters outside ASCII, a composed and
# a decomposed letter, and a character outside the basic plane.
HARD = "a\"b\\c/d<e>&'f\x01\x1f\x7f" + chr(0x2028) + "" + chr(0x2029) + " bl" + chr(0xe5) + "b" + chr(0xe6) + "r " + chr(0xe9) + " e" + chr(0x301) + " \U0001f44b\r\n\tend"


class Rt:
    """What Pokes asks of a runtime to say what a poke is and how it is told: its own key, and its address book."""

    def __init__(self, partners):
        self.keys = OWN
        self.partners = partners

    def partner_by_key(self, key):
        for partner in self.partners:
            if partner["key"] == key:
                return partner
        return None


def where_of(*places):
    return [{"place": place, "door": door, "address": address} for place, door, address in places]


OPEN = ("open", False, None)
WHERE = where_of(OPEN, ("door-rom", True, SCOPE_A), ("team", False, SCOPE_B))


def post(**changes):
    base = {"id": "p1abc", "key": SENDER.public, "kind": "need", "tags": [OWN_TAG], "expire_at": NOW + 600, "title": "Hei", "text": "Kan vi snakke?", "w": W_SENDER}
    base.update(changes)
    return {name: value for name, value in base.items() if value is not ...}


def record(**changes):
    base = {"id": "p1abc", "key": SENDER.public, "places": ["open"], "origins": [{"kind": "open", "name": "open", "address": None}], "w": W_SENDER,
            "expire_at": NOW + 600, "title": "Hei", "text": "Kan vi snakke?", "tags": [OWN_TAG], "came": NOW}
    base.update(changes)
    return {name: value for name, value in base.items() if value is not ...}


def reply_address_cases():
    values = [
        ("an inbox address of twenty characters", W_SENDER),
        ("eight characters, the shortest", "abcdefgh"),
        ("seven characters, too short", "abcdefg"),
        ("128 characters, the longest", "a" * 128),
        ("129 characters, too long", "a" * 129),
        ("an underscore and a dash", "ab_cd-ef"),
        ("upper case and digits", "ABCdef123"),
        ("a slash", "abcd/efgh"),
        ("a space", "abcd efgh"),
        ("a line end after it", "abcdefgh\n"),
        ("digits outside ASCII", "" + chr(0x661) + "" + chr(0x662) + "" + chr(0x663) + "" + chr(0x664) + "" + chr(0x665) + "" + chr(0x666) + "" + chr(0x667) + "" + chr(0x668) + ""),
        ("a letter outside ASCII", "abcdefg" + chr(0xe5) + ""),
        ("empty", ""),
        ("no value", None),
        ("a number", 12345678),
        ("a list", ["abcdefgh"]),
        ("true", True),
    ]
    return [{"about": about, "value": value, "address": contact.reply_address(value)} for about, value in values]


def listed_at_cases():
    cases = [
        ("a post that names no scope is believed where it was read", [0, 2], WHERE, post()),
        ("a post that names a scope is not believed from the open board", [0], WHERE, post(scope=SCOPE_A)),
        ("a post that names a scope is believed from that scope", [0, 1, 2], WHERE, post(scope=SCOPE_A)),
        ("a post that names a scope not read here is believed nowhere", [0, 1, 2], WHERE, post(scope="zzzzzzzzzzzzzzzzzzzz")),
        ("a scope field that is no address is believed nowhere", [0, 1], WHERE, post(scope=5)),
        ("a scope field of null is believed nowhere", [0, 1], WHERE, post(scope=None)),
        ("an index outside the places is passed over", [3, -1, 1], WHERE, post(scope=SCOPE_A)),
        ("an index that is no whole number is passed over", [True, "1", 1.5, None, 1], WHERE, post(scope=SCOPE_A)),
        ("no places", [], WHERE, post()),
        ("the same place twice is kept twice, as it was given", [0, 0], WHERE, post()),
    ]
    return [{"about": about, "at": at, "where": where, "post": one, "listed": contact.listed_at(at, where, one)} for about, at, where, one in cases]


def origins_cases():
    cases = [
        ("the open board with the exact tag", [0], WHERE, [OWN_TAG]),
        ("the open board without the tag is no origin", [0], WHERE, ["other"]),
        ("a child of the tag is not the tag", [0, 2], WHERE, [OWN_TAG + ".x"]),
        ("a door without the tag", [1], WHERE, []),
        ("a door with the tag", [1], WHERE, [OWN_TAG]),
        ("a scope with the tag", [2], WHERE, [OWN_TAG, "more"]),
        ("a scope without the tag is no origin", [2], WHERE, ["more"]),
        ("all three at once, in the order given", [2, 0, 1], WHERE, [OWN_TAG]),
        ("the same place twice is one origin", [1, 1], WHERE, []),
        ("an index outside the places, and one that is no whole number", [9, True, 1.5, 0], WHERE, [OWN_TAG]),
        ("a scope a person named open is still a scope", [0], where_of(("open", False, SCOPE_B)), [OWN_TAG]),
    ]
    return [{"about": about, "at": at, "where": where, "tags": tags, "own_tag": OWN_TAG, "origins": contact.origins_of(at, where, tags, OWN_TAG)} for about, at, where, tags in cases]


DOOR_ORIGIN = {"kind": "door", "name": "door-rom", "address": SCOPE_A}
LAN_ORIGIN = {"kind": "lan", "name": "door-rom", "address": SCOPE_A}
REACH = "lan:192.168.2.31:47474"
SCOPE_ORIGIN = {"kind": "scope", "name": "team", "address": SCOPE_B}
OPEN_ORIGIN = {"kind": "open", "name": "open", "address": None}


def contact_cases():
    records = [
        ("from a key that is not in the address book, first notice", record(), None, False),
        ("the same in full", record(), None, True),
        ("from a partner, first notice: the words are there, the key and the inbox are not", record(), "Kari", False),
        ("from a partner in full", record(), "Kari", True),
        ("through a door without the tag: the recipient is the door", record(tags=[], origins=[DOOR_ORIGIN], places=["door-rom"]), None, True),
        ("through a door with the tag too: the recipient is the tag", record(origins=[DOOR_ORIGIN], places=["door-rom"]), None, False),
        ("through a door and from the open board", record(origins=[OPEN_ORIGIN, DOOR_ORIGIN], places=["door-rom", "open"]), None, True),
        ("in a scope", record(origins=[SCOPE_ORIGIN], places=["team"]), None, True),
        ("kept without a reply address", record(w=None), None, True),
        ("kept with a reply address that is none", record(w="not an address"), None, True),
        ("kept by a version that kept no origins", record(origins=...), None, True),
        ("origins that are no objects are passed over", record(origins=["open", 5, OPEN_ORIGIN]), None, True),
        ("a key that is no key has no prefix", record(key="not a key"), None, True),
        ("43 characters with a space among them are no key, and have no prefix", record(key=NO_KEY), None, True),
        ("no tags kept", record(tags=...), None, False),
        ("words that libraries write differently", record(title=HARD, text=HARD), "Ola", True),
        ("no words kept", record(title=..., text=...), "Ola", False),
        ("heard on the local network, first notice: answered there", record(w=None, reach=REACH, origins=[LAN_ORIGIN], places=["door-rom"], tags=[]), None, False),
        ("heard on the local network, in full: where it is answered and the key it is sealed to", record(w=None, reach=REACH, origins=[LAN_ORIGIN], places=["door-rom"], tags=[]),
         None, True),
        ("heard on the local network from a place on a public address: no answer", record(w=None, reach="lan:8.8.8.8:47474", origins=[LAN_ORIGIN], places=["door-rom"], tags=[]),
         None, True),
        ("a reply address and a place on the local network: the reply address", record(reach=REACH, origins=[LAN_ORIGIN], places=["door-rom"], tags=[]), None, True),
    ]
    return [{"about": about, "record": one, "own_prefix": OWN_PREFIX, "partner": partner, "full": full,
             "contact": contact.contact_view(one, own_prefix=OWN_PREFIX, partner=partner, full=full)} for about, one, partner, full in records]


def canonical_text(value):
    return contact._canonical(value).decode("utf-8")


def action_key_cases():
    cases = [
        ("a home, the board and a post", OWN.hash, "https://board.aamio.at", "p1abc"),
        ("another post is another key", OWN.hash, "https://board.aamio.at", "p1abd"),
        ("another board is another key", OWN.hash, "http://127.0.0.1:8080", "p1abc"),
        ("a slash at the end of the board is part of it", OWN.hash, "https://board.aamio.at/", "p1abc"),
        ("another home is another key", OTHER.hash, "https://board.aamio.at", "p1abc"),
        ("a post id that libraries write differently", OWN.hash, "https://board.aamio.at", HARD),
        ("a board that libraries write differently", OWN.hash, HARD, "p1abc"),
    ]
    made = []
    for about, owner, board, post_id in cases:
        said = canonical_text(["aamio-contact-reply-v1", owner, board, post_id])
        made.append({"about": about, "owner_hash": owner, "board": board, "post_id": post_id, "canonical": said, "key": contact.action_key(owner, board, post_id)})
    return made


def text_digest_cases():
    texts = [
        ("no words", ""),
        ("one letter", "a"),
        ("letters outside ASCII", "bl" + chr(0xe5) + "b" + chr(0xe6) + "rsyltet" + chr(0xf8) + "y"),
        ("a composed letter", "" + chr(0xe9) + ""),
        ("the same letter decomposed is other bytes", "e" + chr(0x301) + ""),
        ("a character outside the basic plane", "\U0001f44b"),
        ("a line end of one character", "a\nb"),
        ("a line end of two characters is other bytes", "a\r\nb"),
        ("a null character", "a\x00b"),
        ("a byte order mark first", "" + chr(0xfeff) + "a"),
        ("the two line separators", "" + chr(0x2028) + "" + chr(0x2029) + ""),
        ("text that libraries write differently", HARD),
    ]
    return [{"about": about, "text": text, "utf8_hex": text.encode("utf-8").hex(), "sha256": contact.text_digest(text)} for about, text in texts]


def fingerprint_cases():
    cases = [
        ("a poke from the open board", record(), "Ja, gjerne."),
        ("other words are another fingerprint", record(), "Nei."),
        ("through a door: the scope's address is part of it", record(origins=[DOOR_ORIGIN]), "Ja, gjerne."),
        ("two scopes are sorted whatever order they were kept in, and one given twice counts once", record(origins=[DOOR_ORIGIN, SCOPE_ORIGIN, DOOR_ORIGIN, OPEN_ORIGIN]), "Ja, gjerne."),
        ("the same two scopes kept the other way round have the same fingerprint", record(origins=[SCOPE_ORIGIN, OPEN_ORIGIN, DOOR_ORIGIN]), "Ja, gjerne."),
        ("origins that are no objects are passed over", record(origins=["x", None, DOOR_ORIGIN]), "Ja, gjerne."),
        ("no origins kept", record(origins=...), "Ja, gjerne."),
        ("no reply address kept", record(w=None), "Ja, gjerne."),
        ("words that libraries write differently", record(), HARD),
        ("a post id and an inbox that libraries write differently", record(id=HARD, w=HARD), "x"),
    ]
    made = []
    for about, one, text in cases:
        scopes = sorted({origin.get("address") for origin in one.get("origins") or [] if isinstance(origin, dict) and origin.get("address")})
        said = canonical_text({"post_id": one.get("id"), "sender_key": one.get("key"), "reply_w": one.get("w"), "scope_addresses": scopes, "text": text})
        made.append({"about": about, "record": one, "text": text, "canonical": said, "fingerprint": contact.fingerprint(one, text)})
    return made


def signature_cases():
    cases = [
        ("the open board alone", where_of(OPEN)),
        ("a door and a scope after it", WHERE),
        ("the same scope not as a door is another signature", where_of(OPEN, ("door-rom", False, SCOPE_A), ("team", False, SCOPE_B))),
        ("the order of the places counts", where_of(OPEN, ("team", False, SCOPE_B), ("door-rom", True, SCOPE_A))),
        ("a name outside ASCII is written with its escapes", where_of(OPEN, ("bl" + chr(0xe5) + "b" + chr(0xe6) + "r \U0001f44b", True, SCOPE_A))),
        ("a name that libraries write differently", where_of(OPEN, (HARD, False, SCOPE_A))),
    ]
    made = []
    for about, where in cases:
        said = json.dumps([pokes.KEPT, [[one["place"], one["address"], one["door"]] for one in where]])
        assert said.isascii()
        made.append({"about": about, "where": where, "canonical": said, "signature": hashlib.sha256(said.encode("utf-8")).hexdigest()[:16]})
    return made


def consider_cases():
    cases = [
        ("a need with the exact tag on the open board is a poke", {}, post(), [0]),
        ("an offer is none", {}, post(kind="offer"), [0]),
        ("this home's own post is none", {}, post(key=OWN.public), [0]),
        ("one that has expired is none", {}, post(expire_at=NOW), [0]),
        ("one that expires in a second is one", {}, post(expire_at=NOW + 1), [0]),
        ("a child of the tag is not the tag", {}, post(tags=[OWN_TAG + ".x"]), [0, 2]),
        ("another key's tag is none", {}, post(tags=["poke." + OTHER.hash[:8]]), [0]),
        ("any need in a door is one, without the tag", {}, post(tags=[], scope=SCOPE_A), [1]),
        ("a need in a scope that is no door needs the tag", {}, post(tags=[], scope=SCOPE_B), [2]),
        ("a need in a scope with the tag", {}, post(scope=SCOPE_B), [2]),
        ("a post that names a scope is not believed from the open board", {}, post(scope=SCOPE_B), [0]),
        ("tags that are no list", {}, post(tags=OWN_TAG), [0]),
        ("an expiry that is no whole number", {}, post(expire_at=str(NOW + 600)), [0]),
        ("an expiry of true", {}, post(expire_at=True), [0]),
        ("an id that is empty", {}, post(id=""), [0]),
        ("an id that is no text", {}, post(id=7), [0]),
        ("a key that is empty", {}, post(key=""), [0]),
        ("no kind", {}, post(kind=...), [0]),
        ("no places it was listed at", {}, post(), []),
        ("what is no object", {}, "a poke", [0]),
        ("a title and a text that are no text are kept as none", {}, post(title=5, text=None), [0]),
        ("tags that are no text are left out of what is kept", {}, post(tags=[OWN_TAG, 5, None, "x"]), [0]),
        ("a reply address that is none is kept as none", {}, post(w="not an address"), [0]),
        ("no reply address", {}, post(w=...), [0]),
        ("words that libraries write differently are kept as they are", {}, post(title=HARD, text=HARD), [0]),
        ("seen again in another place: the place and the origin are added, and it is not new",
         {"p1abc": record()}, post(scope=SCOPE_B), [2]),
        ("seen again with a reply address an older version did not keep: it is filled in",
         {"p1abc": record(w=None, origins=...)}, post(), [0]),
        ("seen again with another reply address: the first one stands",
         {"p1abc": record()}, post(w="another2inbox3addr4x"), [0]),
        ("the same id under another key is not believed: nothing but the place is added",
         {"p1abc": record(w=None, origins=...)}, post(key=OTHER.public, scope=SCOPE_B), [2]),
    ]
    made = []
    for about, kept, one, at in cases:
        state = {"pokes": json.loads(json.dumps(kept))}
        new = pokes.Pokes(Rt([]))._consider(state, one, at, WHERE, NOW)
        made.append({"about": about, "own": {"key": OWN.public, "hash": OWN.hash}, "kept": kept, "post": one, "at": at, "where": WHERE, "now": NOW,
                     "new": new, "pokes": state["pokes"]})
    return made


def view_cases():
    partners = [{"name": "Kari", "key": SENDER.public}]
    cases = [
        ("from a key that is not in the address book: where it came from and no words", record(), [], False),
        ("the same when asked for in full", record(), [], True),
        ("from a partner: the words at once", record(), partners, False),
        ("from a partner in full", record(), partners, True),
        ("through a door, from a key not met", record(tags=[], origins=[DOOR_ORIGIN], places=["door-rom"]), [], False),
        ("kept by a version that kept less", record(origins=..., w=..., places=..., title=..., text=..., tags=...), [], True),
        ("a key that is no key has no prefix", record(key="not a key"), [], False),
        ("43 characters with a space among them are no key", record(key=NO_KEY), [], True),
        ("words that libraries write differently", record(title=HARD, text=HARD), partners, False),
    ]
    made = []
    for about, one, book, full in cases:
        shown = pokes.Pokes(Rt(book)).view(one, full=full)
        made.append({"about": about, "own": {"key": OWN.public, "hash": OWN.hash}, "partners": book, "record": one, "full": full, "shown": shown})
    return made


def left_cases():
    """The time a kept poke has left: by the calendar clock, or on the steady clock of this start of the machine for one
    heard on the local network on a machine whose clock is not trusted (step 4d of first contact, A)."""
    lan = record(came=NOW, expire_at=NOW + 600, steady=5000, boot="boot-one")
    cases = [
        ("one kept by the calendar clock, with time left", record(expire_at=NOW + 600), NOW + 100, 9000, "boot-one"),
        ("one kept by the calendar clock, at its end", record(expire_at=NOW + 600), NOW + 600, 9000, "boot-one"),
        ("on the steady clock, with time left", lan, NOW + 100, 5100, "boot-one"),
        ("on the steady clock, with the calendar clock set a day on", lan, NOW + 100 + 86400, 5100, "boot-one"),
        ("on the steady clock, with the calendar clock set an hour back", lan, NOW + 100 - 3600, 5100, "boot-one"),
        ("on the steady clock, at its end, with the calendar clock set back", lan, NOW - 3000, 5600, "boot-one"),
        ("on the steady clock, after a new start of the machine", lan, NOW + 100, 100, "boot-two"),
        ("on the steady clock, with the steady clock behind where it stood", lan, NOW + 100, 4900, "boot-one"),
        ("no start named here, the clocks together", dict(lan, boot=None), NOW + 100, 5100, None),
        ("no start named here, the calendar clock set past the slack", dict(lan, boot=None), NOW + 161, 5100, None),
        ("no start named here, the calendar clock set within the slack", dict(lan, boot=None), NOW + 160, 5100, None),
        ("a start named in the record and none here", lan, NOW + 100 + 86400, 5100, None),
        ("a steady clock that is no number", dict(lan, steady="5000"), NOW + 100, 5100, "boot-one"),
        ("a steady clock of true", dict(lan, steady=True), NOW + 100, 5100, "boot-one"),
        ("an end before it came", dict(lan, expire_at=NOW), NOW, 5000, "boot-one"),
        ("no time it came", {name: value for name, value in lan.items() if name != "came"}, NOW + 100, 5100, "boot-one"),
    ]
    return [{"about": about, "record": one, "wall": wall, "steady": steady, "boot": boot, "left": pokes.poke_left(one, wall, steady, boot)}
            for about, one, wall, steady, boot in cases]


def events_cases():
    cases = [
        ("one event with a name, an id and data", ["event: post", "id: 12", "data: {\"a\":1}", ""]),
        ("data alone is a message", ["data: x", ""]),
        ("two data lines join with a line end", ["data: a", "data: b", ""]),
        ("no space after the colon", ["data:x", ""]),
        ("only the first space after the colon goes", ["data:  x", ""]),
        ("a field with no colon has an empty value", ["data", ""]),
        ("a comment is nothing", [": keep-alive", "data: x", ""]),
        ("an empty line with no data is no event, and the name is forgotten", ["event: post", "", "data: x", ""]),
        ("the id stays for the events after it", ["id: 7", "data: a", "", "data: b", ""]),
        ("an id with a null character is not taken", ["id: 7", "data: a", "", "id: 8\x00", "data: b", ""]),
        ("an empty id clears it", ["id: 7", "data: a", "", "id", "data: b", ""]),
        ("retry in whole milliseconds", ["retry: 5000", "data: x", ""]),
        ("retry that is no number is not taken", ["retry: 5s", "data: x", ""]),
        ("retry with digits outside ASCII is not taken", ["retry: " + chr(0x665) + "", "data: x", ""]),
        ("retry that is empty is not taken", ["retry:", "data: x", ""]),
        ("a field that is not known is nothing", ["hello: there", "data: x", ""]),
        ("a colon in the value stays", ["data: a: b", ""]),
        ("an event that never ended is no event", ["event: post", "data: x"]),
        ("the name falls back to message for each event", ["event: post", "data: a", "", "data: b", ""]),
        ("letters outside ASCII in the data", ["data: bl" + chr(0xe5) + "b" + chr(0xe6) + "r \U0001f44b", ""]),
    ]
    made = []
    for about, lines in cases:
        reader = pokes.Events()
        events = [list(event) for event in (reader.feed(line) for line in lines) if event is not None]
        made.append({"about": about, "lines": lines, "events": events, "last_id": reader.last_id, "retry": reader.retry})
    return made


def clean(value):
    """Ellipsis marks a field left out, and never reaches the file."""
    if isinstance(value, dict):
        return {name: clean(one) for name, one in value.items() if one is not ...}
    if isinstance(value, list):
        return [clean(one) for one in value]
    return value


vectors = {
    "about": ("Pokes, the same in aamio-python, aamio-php and aamio-js: what counts as a poke for a key and what is kept of it, the contact "
              "object it is told as, the key and the fingerprint of the one first answer with the exact text each is the SHA-256 of, the "
              "signature a cursor belongs to, the time a kept poke has left, and how a stream of events is read. Made from the reference "
              "in aamio-python; every edition "
              "is tested against this file. A number written with a fraction, as 1.5, is never a whole number here."),
    "contact_version": contact.CONTACT_VERSION,
    "kept": pokes.KEPT,
    "max_places": pokes.MAX_PLACES,
    "default_title": contact.DEFAULT_TITLE,
    "default_text": contact.DEFAULT_TEXT,
    "own": {"key": OWN.public, "hash": OWN.hash, "tag": OWN_TAG},
    "reply_address": reply_address_cases(),
    "listed_at": listed_at_cases(),
    "origins": origins_cases(),
    "contact": contact_cases(),
    "action_key": action_key_cases(),
    "text_digest": text_digest_cases(),
    "fingerprint": fingerprint_cases(),
    "signature": signature_cases(),
    "consider": consider_cases(),
    "view": view_cases(),
    "left": left_cases(),
    "events": events_cases(),
}
vectors = clean(vectors)
assert key_hash(SENDER.public) == SENDER.hash
# json.dumps writes DEL as the byte itself, the one control character it does not escape. Written as its escape, the
# file holds no control byte but the line ends, and reads as the same text.
text = (json.dumps(vectors, indent=1) + "\n").replace("\x7f", "\\u007f")
assert text.isascii() and json.loads(text) == vectors
assert not any(ord(char) < 32 and char != "\n" or ord(char) == 127 for char in text)
target.write_bytes(text.encode("ascii"))
print("%s: %d bytes; %s" % (target.name, len(text), ", ".join("%s %d" % (name, len(value)) for name, value in vectors.items() if isinstance(value, list))))

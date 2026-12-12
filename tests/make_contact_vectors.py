"""Makes tests/contact_vectors.json from the reference in this repository: the record of a contact, the time it has
left, which answer fits it, how it is shown, and what a poke sent with a card goes by.

    python -B tests/make_contact_vectors.py [file to write]

Nothing here is the reference: every expected value comes from aamio.contact, read from src beside this folder.
tests/test_contact_vectors.py holds the reference to the file, and aamio-js and aamio-php are tested against copies of
it: test/contact_vectors.json and tests/contact_vectors.json there are this file byte for byte, so after a change here
the file is made again and copied to both. The cards and their proofs are the ones of tests/card_vectors.json.

A number written with a fraction here is never a whole number, since 1.0 is a whole number to JavaScript and not to
the other two, and the fractions are halves, quarters and eighths, which every runtime holds exactly.
"""
import json
import sys
from pathlib import Path

checkout = Path(__file__).resolve().parent.parent
target = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else checkout / "tests" / "contact_vectors.json"
sys.path.insert(0, str(checkout / "src"))

from aamio import contact  # noqa: E402
from aamio.crypto import Keys  # noqa: E402
from aamio.errors import CodedValueError  # noqa: E402

CARDS = json.loads((checkout / "tests" / "card_vectors.json").read_text(encoding="utf-8"))["proof"]
OWNER = CARDS["public_key"]
ANSWERER = Keys(bytes([4]) * 32)
OTHER = Keys(bytes([5]) * 32)
POST = "p0st1d2of3the4poke5x"
W = "w7sender2inbox3addr4"
BOOT = "50a539fb-75a7-4164-9fac-af48abacb80a"
OTHER_BOOT = "6b1c2d3e-0000-4111-8222-333344445555"
WALL = 1797000000
STEADY = 5000.5


def record_cases():
    cases = [
        ("a knock with a card", {"post_id": POST, "role": "knocker", "wall": WALL, "steady": STEADY, "boot": BOOT, "key": OWNER, "expect": {"key": OWNER}, "w": None,
                                 "via": ["lan:192.168.2.22:47474", "internet"], "name": "field", "card": True, "ttl": 3600}),
        ("a knock for a prefix", {"post_id": POST, "role": "knocker", "wall": WALL, "steady": STEADY, "boot": None, "key": None, "expect": {"prefix": ANSWERER.hash[:8]}, "w": None,
                                  "via": None, "name": None, "card": False, "ttl": 3600}),
        ("a knock through a door with no card", {"post_id": POST, "role": "knocker", "wall": WALL, "steady": STEADY, "boot": BOOT, "key": None, "expect": None, "w": None, "via": [],
                                                 "name": None, "card": False, "ttl": 3600}),
        ("an answer", {"post_id": POST, "role": "answerer", "wall": WALL, "steady": STEADY, "boot": BOOT, "key": OTHER.public, "expect": None, "w": W, "via": [], "name": None,
                       "card": False, "ttl": 3600}),
        ("a time above an hour is an hour", {"post_id": POST, "role": "answerer", "wall": WALL, "steady": STEADY, "boot": BOOT, "key": OTHER.public, "expect": None, "w": W, "via": [],
                                             "name": None, "card": False, "ttl": 7200}),
        ("a time of nothing is a second", {"post_id": POST, "role": "answerer", "wall": WALL, "steady": STEADY, "boot": BOOT, "key": OTHER.public, "expect": None, "w": W, "via": [],
                                           "name": None, "card": False, "ttl": 0}),
        ("the steady clock is kept as it was read, to its last digit", {"post_id": POST, "role": "answerer", "wall": WALL, "steady": 123.4567, "boot": BOOT, "key": OTHER.public, "expect": None, "w": W,
                                                      "via": [], "name": None, "card": False, "ttl": 600}),
        ("a start of the machine with no name is none", {"post_id": POST, "role": "answerer", "wall": WALL, "steady": 7, "boot": "", "key": OTHER.public, "expect": None, "w": W,
                                                         "via": [], "name": None, "card": False, "ttl": 600}),
        ("an answer on the local network", {"post_id": POST, "role": "answerer", "wall": WALL, "steady": STEADY, "boot": BOOT, "key": OTHER.public, "expect": None, "w": None,
                                            "lan": "lan:192.168.2.31:47474", "via": [], "name": None, "card": False, "ttl": 3600}),
        ("a knock on the local network", {"post_id": POST, "role": "knocker", "wall": WALL, "steady": STEADY, "boot": BOOT, "key": OWNER, "expect": {"key": OWNER}, "w": None,
                                          "pending_lan": "lan:192.168.2.22:47474", "via": ["lan:192.168.2.22:47474", "internet"], "name": "field", "card": True,
                                          "ttl": 3600}),
    ]
    made = []
    for about, args in cases:
        given = dict(args)
        made.append({"about": about, "args": args, "record": contact.contact_record(given.pop("post_id"), given.pop("role"), **given)})
    return made


def held(**changes):
    one = contact.contact_record(POST, "answerer", wall=WALL, steady=STEADY, boot=BOOT, key=OTHER.public, w=W)
    for name, value in changes.items():
        if value is ...:
            del one[name]
        else:
            one[name] = value
    return one


def left_cases():
    cases = [
        ("just made", held(), WALL, STEADY, BOOT),
        ("asked at the very reading it was made at, which is no whole thousandth of a second", held(steady=439304.19961), WALL, 439304.19961, BOOT),
        ("asked a hundredth of a millisecond before the reading it was made at", held(steady=439304.19961), WALL, 439304.1996, BOOT),
        ("ten minutes on", held(), WALL + 600, STEADY + 600, BOOT),
        ("an eighth of a second before its end", held(), WALL + 3600, STEADY + 3599.875, BOOT),
        ("at its end", held(), WALL + 3600, STEADY + 3600, BOOT),
        ("past its end", held(), WALL + 4000, STEADY + 4000, BOOT),
        ("a shorter time, at its end", held(ttl=600), WALL + 600, STEADY + 600, BOOT),
        ("a shorter time, half a second before", held(ttl=600), WALL + 600, STEADY + 599.5, BOOT),
        ("the steady clock is before the record: another start of the machine", held(), WALL + 100, STEADY - 0.5, BOOT),
        ("another start of the machine by its name", held(), WALL + 100, STEADY + 100, OTHER_BOOT),
        ("the reader has no name for this start, the record has one", held(), WALL + 100, STEADY + 100, None),
        ("the record has no name for its start, the reader has one", held(boot=None), WALL + 100, STEADY + 100, BOOT),
        ("neither has a name for the start", held(boot=None), WALL + 100, STEADY + 100, None),
        ("the calendar clock was set forward by more than the slack", held(), WALL + 100 + 61, STEADY + 100, BOOT),
        ("the calendar clock was set back by more than the slack", held(), WALL + 100 - 61, STEADY + 100, BOOT),
        ("the clocks are apart by the slack exactly", held(), WALL + 100 + 60, STEADY + 100, BOOT),
        ("the clocks are apart by the slack exactly, the other way", held(), WALL + 100 - 60, STEADY + 100, BOOT),
        ("a day later after a new start where the steady clock is past the record's", held(boot=None), WALL + 86400, STEADY + 100, None),
        ("a time above an hour in the record", held(ttl=7200), WALL + 100, STEADY + 100, BOOT),
        ("a time of nothing in the record", held(ttl=0), WALL, STEADY, BOOT),
        ("a time that is text", held(ttl="3600"), WALL + 100, STEADY + 100, BOOT),
        ("a time that is true", held(ttl=True), WALL, STEADY, BOOT),
        ("a time with a fraction", held(ttl=600.5), WALL + 100, STEADY + 100, BOOT),
        ("made at a fraction of a second", held(made_at=WALL + 0.5), WALL + 100, STEADY + 100, BOOT),
        ("made at a text", held(made_at=str(WALL)), WALL + 100, STEADY + 100, BOOT),
        ("no time it was made at", held(made_at=...), WALL + 100, STEADY + 100, BOOT),
        ("a steady clock that is text", held(steady="5000.5"), WALL + 100, STEADY + 100, BOOT),
        ("a steady clock that is a whole number", held(steady=5000), WALL + 100, 5100, BOOT),
        ("no steady clock", held(steady=...), WALL + 100, STEADY + 100, BOOT),
        ("no id", held(id=...), WALL + 100, STEADY + 100, BOOT),
        ("an id that is empty", held(id=""), WALL + 100, STEADY + 100, BOOT),
        ("an id that is a number", held(id=7), WALL + 100, STEADY + 100, BOOT),
        ("a role that is none of the two", held(role="partner"), WALL + 100, STEADY + 100, BOOT),
        ("the one who knocked", held(role="knocker", key=None, w=None, expect=None), WALL + 100, STEADY + 100, BOOT),
        ("a list where a record goes", [POST, "answerer"], WALL, STEADY, BOOT),
        ("nothing where a record goes", None, WALL, STEADY, BOOT),
        ("a text where a record goes", POST, WALL, STEADY, BOOT),
    ]
    return [{"about": about, "record": one, "wall": wall, "steady": steady, "boot": boot, "left": contact.contact_left(one, wall, steady, boot)} for about, one, wall, steady, boot in cases]


def knocked(**changes):
    one = contact.contact_record(POST, "knocker", wall=WALL, steady=STEADY, boot=BOOT)
    one.update(changes)
    return one


def fits_cases():
    cases = [
        ("the key the card named", knocked(key=OWNER, expect={"key": OWNER}, card=True), OWNER),
        ("another key than the card named", knocked(key=OWNER, expect={"key": OWNER}, card=True), OTHER.public),
        ("the key the address book named, before any answer", knocked(expect={"key": ANSWERER.public}), ANSWERER.public),
        ("another key than the address book named", knocked(expect={"key": ANSWERER.public}), OTHER.public),
        ("a key with the prefix the poke was for", knocked(expect={"prefix": ANSWERER.hash[:8]}), ANSWERER.public),
        ("a key with another prefix", knocked(expect={"prefix": ANSWERER.hash[:8]}), OTHER.public),
        ("text that is no key, for a prefix", knocked(expect={"prefix": ANSWERER.hash[:8]}), "a-key-that-is-no-key"),
        ("through a door with no card, whoever answers first", knocked(), OTHER.public),
        ("through a door, the key that answered first, again", knocked(key=OTHER.public, w=W), OTHER.public),
        ("through a door, another key after the first answer", knocked(key=OTHER.public, w=W), ANSWERER.public),
        ("the key held counts before what was expected", knocked(key=OTHER.public, expect={"prefix": ANSWERER.hash[:8]}), ANSWERER.public),
        ("what was expected is of no kind kept here", knocked(expect={"name": "ola"}), OTHER.public),
        ("what was expected is a text", knocked(expect=ANSWERER.hash[:8]), OTHER.public),
        ("the record of the one who answered", held(), OTHER.public),
        ("nothing where a record goes", None, OTHER.public),
    ]
    return [{"about": about, "record": one, "key": key, "why_not": contact.contact_fits(one, key)} for about, one, key in cases]


def summary_cases():
    cases = [
        ("a knock with a card, no answer yet", knocked(key=OWNER, expect={"key": OWNER}, card=True, via=["lan:192.168.2.22:47474", "internet"], name="field"), 3600),
        ("a knock with a card, answered", knocked(key=OWNER, expect={"key": OWNER}, card=True, via=["lan"], w=W), 1800.5),
        ("a knock for a prefix, no answer yet", knocked(expect={"prefix": ANSWERER.hash[:8]}), 12.125),
        ("a knock through a door, no answer yet", knocked(), 0.125),
        ("the one who answered", held(), 3599),
        ("a reply address that is none is not shown as one", held(w="no"), 100),
        ("a key that is empty is no key", held(key=""), 100),
        ("what is no text in via is left out", held(via=["lan", 7, None, "bt:00:00:5E:00:53:01"]), 100),
        ("a key that is no key has no prefix", held(key="a-key-that-is-no-key"), 100),
        ("a knock with a card, answered on the local network", knocked(key=OWNER, expect={"key": OWNER}, card=True, via=["lan:192.168.2.22:47474"], lan="lan:192.168.2.22:47474"), 900),
        ("the one who answered on the local network", held(w=None, lan="lan:192.168.2.31:47474"), 3000),
        ("a place on the local network that is a public address is none", held(w=None, lan="lan:8.8.8.8:47474"), 100),
        ("a place on the local network that is no place is none", held(w=None, lan="192.168.2.31:47474"), 100),
        ("a knock on the local network waits for its answer, where it went not shown", knocked(key=OWNER, expect={"key": OWNER}, card=True, via=["lan:192.168.2.22:47474"],
                                                                                                 pending_lan="lan:192.168.2.22:47474"), 3590),
    ]
    return [{"about": about, "record": one, "left": left, "summary": contact.contact_summary(one, left)} for about, one, left in cases]


def knock_cases():
    made = []
    for case in CARDS["cases"]:
        for about, own in (("", ANSWERER.public),) + ((("%s, shown to the home that made it" % case["id"], OWNER),) if case["id"] == "valid" else ()):
            one = {"about": about or case["id"], "card": case["card"], "proof": case["proof"], "now": case["now"], "own_key": own}
            try:
                one["knock"] = contact.card_knock(case["card"], case["proof"], case["now"], own)
            except CodedValueError as error:
                one["refused"] = error.error_code
                one["message"] = str(error)
            made.append(one)
    return made


vectors = {
    "about": ("The contact, the same in aamio-python, aamio-php and aamio-js: the record a home writes when a poke is sent or first answered, the "
              "seconds it has left on the machine's steady clock, which answer fits the contact of the one who knocked, how a contact is "
              "shown, and what a poke sent with a card goes by. Made from the reference in aamio-python; every edition is tested against "
              "this file. The cards and proofs are those of card_vectors.json. A number written with a fraction is never a whole number here."),
    "ttl": contact.CONTACT_TTL,
    "most": contact.CONTACTS_MOST,
    "slack": contact.CONTACT_SLACK,
    "roles": list(contact.CONTACT_ROLES),
    "fields": list(contact.CONTACT_FIELDS),
    "record": record_cases(),
    "left": left_cases(),
    "fits": fits_cases(),
    "summary": summary_cases(),
    "knock": knock_cases(),
}


def whole(value):
    """A number that is whole is written as one: 3600 and never 3600.0, which the three runtimes do not read alike."""
    if isinstance(value, dict):
        return {name: whole(one) for name, one in value.items()}
    if isinstance(value, list):
        return [whole(one) for one in value]
    if type(value) is float and value == int(value):
        return int(value)
    return value


vectors = whole(vectors)
text = json.dumps(vectors, indent=1) + "\n"
assert text.isascii() and json.loads(text) == vectors
assert not any(ord(char) < 32 and char != "\n" or ord(char) == 127 for char in text)
target.write_bytes(text.encode("ascii"))
print("%s: %d bytes; %s" % (target.name, len(text), ", ".join("%s %d" % (name, len(value)) for name, value in vectors.items() if isinstance(value, list))))

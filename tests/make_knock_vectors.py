"""Makes tests/knock_vectors.json from the reference in this repository: a poke on the local network, as knock.py makes
and reads it.

    python -B tests/make_knock_vectors.py [file to write]

Nothing here is the reference: every expected value comes from aamio.knock, read from src beside this folder.
tests/test_knock_vectors.py holds the reference to the file, and aamio-js and aamio-php are tested against copies of
it: test/knock_vectors.json and tests/knock_vectors.json there are this file byte for byte, so after a change here the
file is made again and copied to both.

A datagram is written as hex, since some are no UTF-8 at all. The bodies made by hand are signed with the same key as
the ones make writes, so each case has one fault, and a reader that is stricter or looser than the reference about it
answers otherwise. No string in this file holds half of a surrogate pair, which PHP's JSON reader turns down: such a
string is written inside a datagram, as JSON escapes there.
"""
import hashlib
import json
import sys
from pathlib import Path

checkout = Path(__file__).resolve().parent.parent
target = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else checkout / "tests" / "knock_vectors.json"
sys.path.insert(0, str(checkout / "src"))

from aamio import knock  # noqa: E402
from aamio.crypto import Keys  # noqa: E402

KNOCKER = Keys(bytes([7]) * 32)
OTHER = Keys(bytes([8]) * 32)
CARDS = json.loads((checkout / "tests" / "card_vectors.json").read_text(encoding="utf-8"))["proof"]["cases"]
CARD = next(case["card"] for case in CARDS if case["id"] == "valid")
REACH = "lan:192.168.2.31:47474"
MADE = 1797000000
SMILE = chr(0x1F600)
LINE_SEPARATOR = chr(0x2028)


def body_of(**changes):
    """The body make writes, as text, with fields changed or taken out (a value of ...)."""
    fields = {"v": 1, "card": CARD, "key": KNOCKER.public, "reach": REACH, "title": "Hei", "text": "Er du der?", "made_at": MADE, "ttl": 1800}
    for name, value in changes.items():
        if value is ...:
            del fields[name]
        else:
            fields[name] = value
    return json.dumps(fields, ensure_ascii=False, separators=(",", ":"))


def signed(body, keys=KNOCKER, signature=None):
    """A datagram of body as it is, signed over those bytes."""
    return (knock.MAGIC + body + "\n" + (signature if signature is not None else keys.sign(knock.SIGNING_PREFIX + body))).encode("utf-8")


def raw(body, *parts):
    """A body from text parts, the members written as given: for numbers and escapes json.dumps would write otherwise."""
    return body.replace(*parts)


def read_case(about, data):
    one = {"about": about, "datagram_hex": data.hex()}
    try:
        one["read"] = knock.read(data)
    except knock.NotAKnock as why:
        one["refused"] = why.reason
    return one


def make_case(about, **args):
    full = {"card": CARD, "reach": REACH, "title": "Hei", "text": "Er du der?", "made_at": MADE, "ttl": 1800}
    full.update(args)
    one = {"about": about, "args": full}
    try:
        data = knock.make(KNOCKER, full["card"], full["reach"], full["title"], full["text"], full["made_at"], full["ttl"])
    except knock.NotAKnock as why:
        one["refused"] = why.reason
        return one
    one["datagram_hex"] = data.hex()
    one["read"] = knock.read(data)
    return one


def make_cases():
    return [
        make_case("a knock"),
        make_case("words outside ASCII, a slash, a tab, a control character, DEL and a line separator, written as they are where JSON lets them be",
                  title="Hei p" + chr(0xE5) + " deg " + SMILE, text="Kaffe / te?\t\"ja\" \\ nei" + chr(1) + chr(0x7F) + LINE_SEPARATOR + "slutt"),
        make_case("the shortest time", ttl=60),
        make_case("the longest time", ttl=3600),
        make_case("the first second", made_at=0),
        make_case("the last second there is", made_at=knock.MADE_MOST),
        make_case("a title as long as it may be, counted in characters", title="a" * 119 + SMILE),
        make_case("a text as long as it may be", text="b" * knock.TEXT_MOST),
        make_case("a title of nothing but a no-break space is not blank", title=chr(0xA0)),
        make_case("a title that is blank", title=" \t\r\n"),
        make_case("a title that is empty", title=""),
        make_case("a title a character too long", title="a" * 120 + SMILE),
        make_case("a text that is blank", text="   "),
        make_case("a text a character too long", text="b" * (knock.TEXT_MOST + 1)),
        make_case("a text that is no text", text=7),
        make_case("a place that is a public address", reach="lan:8.8.8.8:47474"),
        make_case("a place with no medium", reach="192.168.2.31:47474"),
        make_case("a time before the first second", made_at=-1),
        make_case("a time past the last second there is", made_at=knock.MADE_MOST + 1),
        make_case("a time with a fraction", made_at=MADE + 0.5),
        make_case("a time that is true", made_at=True),
        make_case("a life too short", ttl=59),
        make_case("a life too long", ttl=3601),
        make_case("a card that is no text", card=5),
        make_case("a datagram too large", text=SMILE * 1000),
    ]


def read_cases():
    plain = body_of()
    cases = [
        ("as make writes it", signed(plain)),
        ("spaces, tabs and carriage returns around the members are JSON's own, and a line feed is not, since it ends the body",
         signed(" \t" + json.dumps(json.loads(plain), ensure_ascii=False, separators=(" ,\t", " :\r ")) + "\r ")),
        ("a time written with a fraction of nothing is whole", signed(raw(plain, '"made_at":%d' % MADE, '"made_at":%d.0' % MADE))),
        ("a time written with an exponent is whole", signed(raw(plain, '"made_at":%d' % MADE, '"made_at":1.797e9'))),
        ("a life written with an exponent is whole", signed(raw(plain, '"ttl":1800', '"ttl":1.8E+3'))),
        ("a version written as 1.0 is 1", signed(raw(plain, '"v":1', '"v":1.0'))),
        ("a time written as minus nothing is the first second", signed(raw(plain, '"made_at":%d' % MADE, '"made_at":-0'))),
        ("a time with a fraction", signed(raw(plain, '"made_at":%d' % MADE, '"made_at":%d.5' % MADE))),
        ("a time past the last second there is", signed(body_of(made_at=knock.MADE_MOST + 1))),
        ("a time far past what a whole number holds", signed(raw(plain, '"made_at":%d' % MADE, '"made_at":123456789012345678901234567890'))),
        ("a time too large to be a number", signed(raw(plain, '"made_at":%d' % MADE, '"made_at":1e999'))),
        ("a time before the first second", signed(body_of(made_at=-1))),
        ("a time that is text", signed(body_of(made_at=str(MADE)))),
        ("a time that is true", signed(body_of(made_at=True))),
        ("a life too short", signed(body_of(ttl=59))),
        ("a life too long", signed(body_of(ttl=3601))),
        ("a life that is none", signed(body_of(ttl=None))),
        ("a version of 2", signed(body_of(v=2))),
        ("a version that is true", signed(body_of(v=True))),
        ("a version that is text", signed(body_of(v="1"))),
        ("of two members with one name the last is read", signed(raw(plain, '"title":"Hei"', '"title":"Hallo","title":"Hei"'))),
        ("a member more", signed(raw(plain, '"ttl":1800}', '"ttl":1800,"extra":1}'))),
        ("a member more, named __proto__", signed(raw(plain, '"ttl":1800}', '"ttl":1800,"__proto__":{}}'))),
        ("a member more that differs from one only by case", signed(raw(plain, '"ttl":1800}', '"ttl":1800,"Title":"x"}'))),
        ("a member less", signed(body_of(ttl=...))),
        ("a body that is a list", signed(json.dumps([1, 2]))),
        ("a body that is a string", signed(json.dumps("knock"))),
        ("a body that is not JSON", signed("{not json}")),
        ("a number that is not a number", signed(raw(plain, '"ttl":1800', '"ttl":NaN'))),
        ("a body with a byte order mark", signed(chr(0xFEFF) + plain)),
        ("a title that is blank", signed(body_of(title=" \t\r\n"))),
        ("a title of nothing but a no-break space is not blank", signed(body_of(title=chr(0xA0)))),
        ("a title of nothing but an ideographic space is not blank", signed(body_of(title=chr(0x3000)))),
        ("a title as long as it may be, counted in characters", signed(body_of(title="a" * 119 + SMILE))),
        ("a title a character too long", signed(body_of(title="a" * 120 + SMILE))),
        ("a text a character too long", signed(body_of(text="b" * (knock.TEXT_MOST + 1)))),
        ("a title that is no text", signed(body_of(title=5))),
        ("half of a pair in the text, as an escape", signed(raw(plain, '"text":"Er du der?"', '"text":"Er du der?\\ud800"'))),
        ("half of a pair in the card, as an escape", signed(raw(plain, '"card":"', '"card":"\\udc00'))),
        ("a whole pair as two escapes is the character", signed(raw(plain, '"text":"Er du der?"', '"text":"Er du der? \\ud83d\\ude00"'))),
        ("escapes JSON has are read as what they stand for", signed(raw(plain, '"title":"Hei"', '"title":"H\\u00e9i \\/ \\"du\\""'))),
        ("a key that is no key", signed(body_of(key="no-key"))),
        ("a key with padding", signed(body_of(key=KNOCKER.public + "="))),
        ("a key written in the standard alphabet, with the same bytes and a signature that fits them, is no key",
         signed(body_of(key=KNOCKER.public.replace("-", "+").replace("_", "/")))),
        ("a tab inside a string as it is, not as an escape, is no JSON", signed(raw(plain, '"title":"Hei"', '"title":"H' + chr(9) + 'ei"'))),
        ("a control character inside a string as it is is no JSON", signed(raw(plain, '"text":"Er du der?"', '"text":"Er du der?' + chr(1) + '"'))),
        ("a place on a public address", signed(body_of(reach="lan:8.8.8.8:47474"))),
        ("a place with port 0", signed(body_of(reach="lan:192.168.2.31:0"))),
        ("a place with a port past 65535", signed(body_of(reach="lan:192.168.2.31:65536"))),
        ("a place with a number written with a leading zero", signed(body_of(reach="lan:192.168.02.31:47474"))),
        ("a place that is a name", signed(body_of(reach="lan:printer.local:47474"))),
        ("a card that is no text", signed(body_of(card=5))),
        ("the body changed after it was signed", signed(plain, signature=KNOCKER.sign(knock.SIGNING_PREFIX + body_of(title="Hallo")))),
        ("signed by another key than the one in it", signed(plain, keys=OTHER)),
        ("signed without the prefix", signed(plain, signature=KNOCKER.sign(plain))),
        ("a signature a character short", signed(plain, signature=KNOCKER.sign(knock.SIGNING_PREFIX + plain)[:-1])),
        ("a signature with a character that is not base64url", signed(plain, signature=KNOCKER.sign(knock.SIGNING_PREFIX + plain)[:-1] + "+")),
        ("a line end after the signature", signed(plain) + b"\n"),
        ("a line end inside the body", signed(plain.replace(",", ",\n", 1))),
        ("no magic", signed(plain)[len(knock.MAGIC):]),
        ("another magic", b"AK2\n" + signed(plain)[len(knock.MAGIC):]),
        ("bytes that are no UTF-8", signed(plain).replace(b"Hei", b"H\xffi")),
        ("a datagram too large", signed(body_of(text=SMILE * 1000))),
        ("a datagram as large as it may be", None),
        ("a datagram a byte too large", None),
    ]
    made = []
    for about, data in cases:
        if data is None:
            data = sized(knock.MAX_BYTES if about.endswith("may be") else knock.MAX_BYTES + 1)
        made.append(read_case(about, data))
    return made


def sized(size):
    """A good datagram of exactly size bytes, its card made longer until it is."""
    card = CARD
    while True:
        data = signed(body_of(card=card))
        if len(data) == size:
            return data
        if len(data) > size:
            raise AssertionError("overshot %d with %d" % (size, len(data)))
        card += "x" * (size - len(data))


def reach_cases():
    texts = ["lan:192.168.1.31:47474", "lan:10.0.0.1:1", "lan:10.255.255.255:65535", "lan:172.16.0.1:47474", "lan:172.31.255.254:47474", "lan:172.32.0.1:47474",
             "lan:172.15.255.255:47474", "lan:127.0.0.1:47474", "lan:169.254.1.1:47474", "lan:8.8.8.8:47474", "lan:0.0.0.0:47474", "lan:255.255.255.255:47474",
             "lan:192.168.1.31:0", "lan:192.168.1.31:65536", "lan:192.168.1.31:99999", "lan:192.168.1.31:047474", "lan:192.168.01.31:47474",
             "lan:192.168.1.256:47474", "lan:192.168.1:47474", "lan:192.168.1.31", "LAN:192.168.1.31:47474", " lan:192.168.1.31:47474",
             "lan:192.168.1.31:47474 ", "lan:[::1]:47474", "lan:printer.local:47474", "lan:192.168.1.31:4747" + chr(0x0664), "lan:" + chr(0x0661) + "92.168.1.31:47474", ""]
    return [{"text": text, "reach": knock.reach_of(text)} for text in texts]


def ids_of(cases):
    """The id of each knock read, checked here against its own definition, so the file holds the rule as well."""
    for case in cases:
        found = case.get("read")
        if found is not None:
            data = bytes.fromhex(case["datagram_hex"])
            body = data[len(knock.MAGIC):].decode("utf-8").rpartition("\n")[0]
            assert found["id"] == hashlib.sha256(("%s\n%s" % (found["key"], body)).encode("utf-8")).hexdigest()[:32]
    return cases


vectors = {
    "about": ("A poke on the local network, format 1, the same in aamio-python, aamio-php and aamio-js: what make writes from its arguments, "
              "and what read makes of a datagram, or why it is no knock. Made from the reference in aamio-python; every edition is tested "
              "against this file. Datagrams are hex. The knocker's key is made from seed_hex, the 32 bytes Ed25519 is made from."),
    "magic": knock.MAGIC,
    "signing_prefix_hex": knock.SIGNING_PREFIX.encode("utf-8").hex(),
    "max_bytes": knock.MAX_BYTES,
    "fields": list(knock.FIELDS),
    "ttl_min": knock.TTL_MIN,
    "ttl_max": knock.TTL_MAX,
    "ttl_default": knock.TTL_DEFAULT,
    "title_most": knock.TITLE_MOST,
    "text_most": knock.TEXT_MOST,
    "made_most": knock.MADE_MOST,
    "skew": knock.SKEW,
    "seed_hex": (bytes([7]) * 32).hex(),
    "public_key": KNOCKER.public,
    "make": ids_of(make_cases()),
    "read": ids_of(read_cases()),
    "reach": reach_cases(),
}

text = json.dumps(vectors, indent=1) + "\n"
target.write_text(text, encoding="utf-8", newline="\n")
print("%s: %d bytes; make %d, read %d, reach %d" % (target.name, len(text.encode("utf-8")), len(vectors["make"]), len(vectors["read"]), len(vectors["reach"])))

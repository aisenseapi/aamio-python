"""Pokes against poke_vectors.json, the file aamio-php and aamio-js are tested against as well.

What counts as a poke for a key and what is kept of it, the contact object it is told as, the key and the fingerprint
of the one first answer, the signature a cursor belongs to, and how a stream of events is read: the same from the same
input in all three runtimes, since a home is read by whichever of them runs in it. The file is made from the reference
here; a change to any of this is a change to the file, and the other two editions follow it.

The key of an answer, its fingerprint and the signature are SHA-256 over a text, and the file holds that text beside
each, so an edition that writes JSON another way sees which character differs. Here the text is checked against the
reference and hashed with hashlib alone.
"""

import copy
import hashlib
import json
import os
import subprocess
import sys

import pytest

from aamio import contact, pokes
from aamio.crypto import key_hash

HERE = os.path.dirname(os.path.abspath(__file__))

with open(os.path.join(HERE, "poke_vectors.json"), "rb") as handle:
    RAW = handle.read()
VECTORS = json.loads(RAW.decode("utf-8"))
OWN = VECTORS["own"]


def cases(section):
    return pytest.mark.parametrize("case", VECTORS[section], ids=[case["about"] for case in VECTORS[section]])


class Keys:
    def __init__(self, own):
        self.public, self.hash = own["key"], own["hash"]


class Runtime:
    """What Pokes asks of a runtime to say what a poke is and how it is told: its own key, and its address book."""

    def __init__(self, own, partners=()):
        self.keys = Keys(own)
        self.partners = list(partners)
        self.scopes = []

    def partner_by_key(self, key):
        for partner in self.partners:
            if partner["key"] == key:
                return partner
        return None


def test_the_file_is_plain_ascii_with_no_control_byte_but_its_line_ends_and_says_what_this_version_keeps():
    assert RAW.isascii() and not any(byte < 32 and byte != 10 or byte == 127 for byte in RAW)
    assert VECTORS["contact_version"] == contact.CONTACT_VERSION and VECTORS["kept"] == pokes.KEPT
    assert VECTORS["max_places"] == pokes.MAX_PLACES
    assert (VECTORS["default_title"], VECTORS["default_text"]) == (contact.DEFAULT_TITLE, contact.DEFAULT_TEXT)
    assert key_hash(OWN["key"]) == OWN["hash"] and OWN["tag"] == pokes.poke_tag(OWN["hash"][:8])


def test_the_generator_beside_the_file_makes_the_file_as_it_is(tmp_path):
    # The file is made, never edited by hand: a case added to the generator and not to the file, or the other way
    # round, is found here, and so is a change to the reference that the file does not have yet.
    made = tmp_path / "poke_vectors.json"
    done = subprocess.run([sys.executable, "-B", os.path.join(HERE, "make_poke_vectors.py"), str(made)], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    assert made.read_bytes() == RAW
    with open(os.path.join(HERE, "make_poke_vectors.py"), "rb") as handle:
        assert handle.read().isascii()


@cases("reply_address")
def test_reply_address(case):
    assert contact.reply_address(case["value"]) == case["address"]


@cases("listed_at")
def test_listed_at(case):
    assert contact.listed_at(case["at"], case["where"], case["post"]) == case["listed"]


@cases("origins")
def test_origins(case):
    assert contact.origins_of(case["at"], case["where"], case["tags"], case["own_tag"]) == case["origins"]


@cases("contact")
def test_contact(case):
    record = copy.deepcopy(case["record"])
    assert contact.contact_view(record, own_prefix=case["own_prefix"], partner=case["partner"], full=case["full"]) == case["contact"]
    assert record == case["record"], "a view changes nothing of what is kept"


@cases("action_key")
def test_action_key(case):
    said = contact._canonical(["aamio-contact-reply-v1", case["owner_hash"], case["board"], case["post_id"]])
    assert said.decode("utf-8") == case["canonical"]
    assert case["key"] == "cr-" + hashlib.sha256(case["canonical"].encode("utf-8")).hexdigest()
    assert contact.action_key(case["owner_hash"], case["board"], case["post_id"]) == case["key"]


@cases("text_digest")
def test_text_digest(case):
    assert case["text"].encode("utf-8").hex() == case["utf8_hex"]
    assert case["sha256"] == hashlib.sha256(bytes.fromhex(case["utf8_hex"])).hexdigest()
    assert contact.text_digest(case["text"]) == case["sha256"]


@cases("fingerprint")
def test_fingerprint(case):
    assert case["fingerprint"] == hashlib.sha256(case["canonical"].encode("utf-8")).hexdigest()
    assert contact.fingerprint(case["record"], case["text"]) == case["fingerprint"]
    # The text hashed has the five fields under their names in order, with nothing between them.
    fields = json.loads(case["canonical"])
    assert list(fields) == ["post_id", "reply_w", "scope_addresses", "sender_key", "text"]
    assert fields["text"] == case["text"] and fields["scope_addresses"] == sorted(set(fields["scope_addresses"]))
    assert contact._canonical(fields).decode("utf-8") == case["canonical"]


@cases("signature")
def test_signature(case):
    where = case["where"]
    said = json.dumps([pokes.KEPT, [[one["place"], one["address"], one["door"]] for one in where]])
    assert said == case["canonical"] and said.isascii()
    assert case["signature"] == hashlib.sha256(case["canonical"].encode("ascii")).hexdigest()[:16]
    scopes = where[1:]
    doors_first = [one["door"] for one in scopes] == sorted((one["door"] for one in scopes), reverse=True)
    if where[0] == {"place": "open", "door": False, "address": None} and doors_first:
        # The places as a home makes them: the open board, then its doors, then each other scope it reads.
        runtime = Runtime(OWN)
        runtime.scopes = [{"name": one["place"], "address": one["address"], "key": "a key that reads it"} for one in scopes]
        state = {"doors": [one["place"] for one in scopes if one["door"]]}
        bodies, made, left_out, signature = pokes.Pokes(runtime).places(state)
        assert (made, left_out, signature) == (where, [], case["signature"])
        assert bodies[0] == {"kind": "need", "tags": [OWN["tag"]]}
        for body, one in zip(bodies[1:], scopes):
            assert body == ({"kind": "need", "scope_key": "a key that reads it"} if one["door"] else {"kind": "need", "scope_key": "a key that reads it", "tags": [OWN["tag"]]})


@cases("consider")
def test_consider(case):
    state = {"pokes": copy.deepcopy(case["kept"])}
    post = copy.deepcopy(case["post"])
    new = pokes.Pokes(Runtime(case["own"]))._consider(state, post, case["at"], case["where"], case["now"])
    assert (new, state["pokes"]) == (case["new"], case["pokes"])
    assert post == case["post"], "the post is read and never changed"
    if new:
        kept = state["pokes"][case["post"]["id"]]
        assert list(kept) == ["id", "key", "places", "origins", "w", "expire_at", "title", "text", "tags", "came"]
        assert kept["came"] == case["now"]


@cases("view")
def test_view(case):
    record = copy.deepcopy(case["record"])
    assert pokes.Pokes(Runtime(case["own"], case["partners"])).view(record, full=case["full"]) == case["shown"]
    assert record == case["record"], "a view changes nothing of what is kept"


@cases("left")
def test_left(case):
    assert pokes.poke_left(case["record"], case["wall"], case["steady"], case["boot"]) == case["left"]


@cases("events")
def test_events(case):
    reader = pokes.Events()
    events = [list(event) for event in (reader.feed(line) for line in case["lines"]) if event is not None]
    assert (events, reader.last_id, reader.retry) == (case["events"], case["last_id"], case["retry"])

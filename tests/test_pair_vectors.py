"""Pairing against pair_vectors.json, the file aamio-php and aamio-js are tested against as well.

The commitment and the six digits, what each side makes of each step, what is offered, bound, shown and said, and what
a new partner's name is: the same from the same input in all three runtimes, since the two sides of a pairing may run
any two of them, and a home is read by whichever of them runs in it. The file is made from the reference here; a
change to any of this is a change to the file, and the other two editions follow it.
"""

import copy
import hashlib
import json
import os
import subprocess
import sys

import pytest

from aamio import pair
from aamio.runtime import NEW_PARTNER_NAME, PARTNER_NAME_NEW

HERE = os.path.dirname(os.path.abspath(__file__))

with open(os.path.join(HERE, "pair_vectors.json"), "rb") as handle:
    RAW = handle.read()
VECTORS = json.loads(RAW.decode("utf-8"))


def cases(section):
    return pytest.mark.parametrize("case", VECTORS[section], ids=[case["about"] for case in VECTORS[section]])


def test_the_words_and_the_numbers_are_the_ones_the_file_names():
    assert (pair.PAIR_LABEL, pair.PAIR_VERSION, pair.NUMBER_BYTES, pair.VIA_MOST) == (VECTORS["label"], VECTORS["version"], VECTORS["number_bytes"], VECTORS["via_most"])
    assert (VECTORS["label"], VECTORS["version"], VECTORS["number_bytes"], VECTORS["via_most"]) == ("aamio-pair-v1", 1, 16, 8)
    assert list(pair.PAIR_STEPS) == VECTORS["steps"] and list(pair.PAIR_STATES) == VECTORS["states"] and list(pair.PAIR_FIELDS) == VECTORS["fields"]
    assert pair.PAIR_TEXT == VECTORS["text"] and pair.PAIR_TOLD == VECTORS["told"] and pair.PAIR_NOTED == VECTORS["noted"]
    assert pair.PAIR_OVER == VECTORS["over"] and pair.PAIR_OVER_OTHER == VECTORS["over_other"] and NEW_PARTNER_NAME == VECTORS["new_name"]
    assert pair.PAIR_TOLD_WAITING == VECTORS["told_waiting"] and list(pair.PAIR_YES) == VECTORS["yes"] == ["left", "waiting", "sending"]
    assert list(pair.PAIR_TOLD) == list(VECTORS["told"]), "and in the order they are written"


@cases("commitment")
def test_commitment(case):
    made = pair.pair_commitment(case["id"], case["key_a"], case["key_b"], case["number_a"])
    assert made == case["commitment"]
    # As the file says it is made: sha256 over a JSON list of plain text with no spaces. A device builds the text by hand.
    by_hand = '["aamio-pair-v1","commit","%s","%s","%s","%s"]' % (case["id"], case["key_a"], case["key_b"], case["number_a"])
    assert made == hashlib.sha256(by_hand.encode("ascii")).hexdigest()


@cases("code")
def test_code(case):
    made = pair.pair_code(case["id"], case["key_a"], case["key_b"], case["number_a"], case["number_b"])
    assert made == case["code"] and len(made) == 6 and made.isdigit()
    by_hand = '["aamio-pair-v1","code","%s","%s","%s","%s","%s"]' % (case["id"], case["key_a"], case["key_b"], case["number_a"], case["number_b"])
    assert made == "%06d" % (int.from_bytes(hashlib.sha256(by_hand.encode("ascii")).digest()[:6], "big") % 1000000)


def test_the_digits_change_with_everything_they_are_made_over():
    seen = {case["code"] for case in VECTORS["code"]}
    assert len(seen) == len(VECTORS["code"]), "no two of the file's cases show the same digits"
    assert {case["commitment"] for case in VECTORS["commitment"]} and len({case["commitment"] for case in VECTORS["commitment"]}) == len(VECTORS["commitment"])


@cases("stays")
def test_stays(case):
    assert pair.pair_stays(case["own"], case["their"]) is case["stays"]
    assert pair.pair_stays(case["their"], case["own"]) is not case["stays"], "exactly one of two keys stays"


@cases("number")
def test_number(case):
    assert pair.is_pair_number(case["value"]) is case["fits"]


@cases("id")
def test_id(case):
    assert pair.is_pair_id(case["value"]) is case["fits"]


@cases("media")
def test_media(case):
    before = copy.deepcopy(case["value"])
    assert pair.pair_media(case["value"]) == case["media"] and case["value"] == before


@cases("read")
def test_read(case):
    before = copy.deepcopy(case["data"])
    message, why = pair.pair_read(case["data"])
    assert (message, why) == (case["message"], case["why"]) and case["data"] == before
    assert (message is None) != (why is None)
    if message is not None:
        assert list(message)[:3] == ["v", "id", "step"], "the fields in the order every runtime writes them"


def test_a_version_written_with_a_fraction_is_the_same_number():
    # 1 and 1.0 are one number to JavaScript, and JSON does not tell them apart: the file cannot hold the case.
    assert pair.pair_read({"v": 1.0, "id": "abc", "step": "no"}) == ({"v": 1, "id": "abc", "step": "no"}, None)
    assert pair.pair_read({"v": 1.5, "id": "abc", "step": "no"}) == (None, "not_this_version")


@cases("start")
def test_start(case):
    made, message = pair.pair_start(case["id"], case["own"], case["their"], case["number"])
    assert (made, message) == (case["pair"], case["message"]) and list(made) == VECTORS["fields"] and list(message) == ["v", "id", "step", "commit"]


@cases("join")
def test_join(case):
    before = copy.deepcopy(case["before"])
    made, message = pair.pair_join(case["before"], case["id"], case["number"])
    assert (made, message) == (case["pair"], case["message"]) and case["before"] == before and list(made) == VECTORS["fields"] and list(message) == ["v", "id", "step", "number"]


@cases("reveal")
def test_reveal(case):
    before = copy.deepcopy(case["before"])
    made, message = pair.pair_reveal(case["before"], case["id"], case["own"], case["their"])
    assert (made, message) == (case["pair"], case["message"]) and case["before"] == before and list(made) == VECTORS["fields"] and list(message) == ["v", "id", "step", "number"]


@cases("confirm")
def test_confirm(case):
    before = copy.deepcopy(case["before"])
    made, message = pair.pair_confirm(case["before"], case["id"], case["name"], case["via"])
    assert (made, message) == (case["pair"], case["message"]) and case["before"] == before and list(made) == VECTORS["fields"] and list(message) == ["v", "id", "step", "via"]
    assert made["via"] is not case["via"] and message["via"] is not case["via"], "what was given is copied, never kept"


@cases("refuse")
def test_refuse(case):
    before = copy.deepcopy(case["before"])
    made, message = pair.pair_refuse(case["before"], case["id"])
    assert (made, message) == (case["pair"], case["message"]) and case["before"] == before and list(made) == VECTORS["fields"] and list(message) == ["v", "id", "step"]


@cases("take")
def test_take(case):
    before, sent = copy.deepcopy(case["pair"]), copy.deepcopy(case["message"])
    after, was = pair.pair_take(case["pair"], case["id"], case["own"], case["their"], case["message"])
    assert (after, was) == (case["after"], case["was"])
    assert case["pair"] == before and case["message"] == sent, "what was given is as it was"
    if after is not None:
        assert list(after) == VECTORS["fields"]
    # What changes nothing gives the same pairing back, which is how the runtime knows there is nothing to write.
    assert (after is case["pair"]) == (was in ("same", "unexpected", "kept", "over"))
    assert was in VECTORS["told"]


def test_a_step_from_the_other_side_never_says_this_sides_word():
    for case in VECTORS["take"]:
        said = None if case["pair"] is None else case["pair"]["said"]
        assert case["after"] is None or case["after"]["said"] == said, case["about"]
        if case["after"] is not None and case["after"]["state"] == "agreed":
            assert case["after"]["said"] == "yes" and case["after"]["heard"] == "yes", case["about"]


@cases("is_pair")
def test_is_pair(case):
    assert pair.is_pair(case["pair"]) is case["fits"]


@cases("of")
def test_of(case):
    before = copy.deepcopy(case["record"])
    assert pair.pair_of(case["record"]) == case["pair"] and case["record"] == before
    if case["pair"] is not None:
        assert pair.is_pair(case["pair"]) and list(case["pair"]) == VECTORS["fields"]


@cases("next")
def test_next(case):
    assert pair.pair_next(case["pair"]) == case["next"]


@cases("message")
def test_message(case):
    before = copy.deepcopy(case["pair"])
    assert pair.pair_message(case["pair"], case["id"]) == case["message"] and case["pair"] == before


@cases("offer")
def test_offer(case):
    before = copy.deepcopy((case["card_via"], case["here"]))
    assert pair.pair_offer(case["role"], case["card_via"], case["here"]) == case["offer"] and (case["card_via"], case["here"]) == before


@cases("chosen")
def test_chosen(case):
    assert pair.pair_chosen(case["role"], case["via"], case["their_via"]) == case["chosen"]
    other = "answerer" if case["role"] == "knocker" else "knocker"
    assert pair.pair_chosen(other, case["their_via"], case["via"]) == case["chosen"], "the other side, reading the two lists from where it stands, binds the same"


@cases("view")
def test_view(case):
    before = copy.deepcopy(case["pair"])
    shown = pair.pair_view(case["pair"])
    assert shown == case["view"] and case["pair"] == before
    if shown is not None:
        assert list(shown) == ["state", "started_by", "code", "you", "they", "name", "bound", "why"]
        assert (shown["code"] is not None) == (shown["state"] in ("code", "agreed")), "the digits are shown while they are to be compared, and not after"


@cases("said")
def test_said(case):
    assert pair.pair_said(case["id"], case["view"], case.get("yes", "left")) == case["said"]


@cases("digest")
def test_digest(case):
    assert isinstance(case["message"], dict) and case["message"]["step"] in pair.PAIR_STEPS
    assert pair.pair_digest(case["message"]) == case["digest"]
    assert case["digest"] == hashlib.sha256(json.dumps(case["message"], separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


@cases("name")
def test_name(case):
    assert (PARTNER_NAME_NEW.fullmatch(case["name"]) is not None) is case["fits"]


def test_the_file_is_what_the_reference_makes(tmp_path):
    made = tmp_path / "pair_vectors.json"
    subprocess.run([sys.executable, "-B", os.path.join(HERE, "make_pair_vectors.py"), str(made)], check=True, capture_output=True, timeout=300)
    assert made.read_bytes() == RAW, "tests/pair_vectors.json is no longer what tests/make_pair_vectors.py makes: make it again, and copy it to aamio-js and aamio-php"

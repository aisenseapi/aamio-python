"""The contact against contact_vectors.json, the file aamio-php and aamio-js are tested against as well.

The record a home writes when a poke is sent or first answered, the seconds it has left, which answer fits it, how it
is shown, and what a poke sent with a card goes by: the same from the same input in all three runtimes, since a home is
read by whichever of them runs in it. The file is made from the reference here; a change to any of this is a change to
the file, and the other two editions follow it.
"""

import copy
import json
import os
import subprocess
import sys

import pytest

from aamio import contact
from aamio.errors import CodedValueError

HERE = os.path.dirname(os.path.abspath(__file__))

with open(os.path.join(HERE, "contact_vectors.json"), "rb") as handle:
    RAW = handle.read()
VECTORS = json.loads(RAW.decode("utf-8"))


def cases(section):
    return pytest.mark.parametrize("case", VECTORS[section], ids=[case["about"] for case in VECTORS[section]])


def test_the_numbers_are_the_ones_the_file_names():
    assert (contact.CONTACT_TTL, contact.CONTACTS_MOST, contact.CONTACT_SLACK) == (VECTORS["ttl"], VECTORS["most"], VECTORS["slack"]) == (3600, 8, 60)
    assert list(contact.CONTACT_ROLES) == VECTORS["roles"] and list(contact.CONTACT_FIELDS) == VECTORS["fields"]


@cases("record")
def test_record(case):
    args = copy.deepcopy(case["args"])
    made = contact.contact_record(args.pop("post_id"), args.pop("role"), **args)
    assert made == case["record"] and list(made) == VECTORS["fields"], "the same fields, in the order every runtime writes them"
    assert type(made["made_at"]) is int and type(made["ttl"]) is int and 1 <= made["ttl"] <= VECTORS["ttl"]


@cases("left")
def test_left(case):
    before = copy.deepcopy(case["record"])
    assert contact.contact_left(case["record"], case["wall"], case["steady"], case["boot"]) == case["left"]
    assert case["record"] == before, "asking changes nothing"


def test_a_contact_never_has_more_than_its_time_left_whatever_the_clocks_say():
    # Every case of the file, and each of them asked with the steady clock anywhere from a day before to a day after.
    for case in VECTORS["left"]:
        for steady in (case["steady"] - 86400, case["steady"] - 1, case["steady"], case["steady"] + 59, case["steady"] + 3599, case["steady"] + 86400):
            left = contact.contact_left(case["record"], case["wall"], steady, case["boot"])
            assert 0 <= left <= VECTORS["ttl"]


@cases("fits")
def test_fits(case):
    assert contact.contact_fits(case["record"], case["key"]) == case["why_not"]


@cases("summary")
def test_summary(case):
    shown = contact.contact_summary(case["record"], case["left"])
    assert shown == case["summary"] and list(shown) == ["id", "role", "state", "hash_prefix", "key", "w", "lan", "via", "card", "ends_in"]
    assert type(shown["ends_in"]) is int and shown["ends_in"] >= 1


@cases("knock")
def test_knock(case):
    if "knock" in case:
        assert contact.card_knock(case["card"], case["proof"], case["now"], case["own_key"]) == case["knock"]
    else:
        with pytest.raises(CodedValueError) as refused:
            contact.card_knock(case["card"], case["proof"], case["now"], case["own_key"])
        assert (refused.value.error_code, str(refused.value)) == (case["refused"], case["message"])


def test_only_a_card_that_is_verified_is_knocked_on():
    with open(os.path.join(HERE, "card_vectors.json"), encoding="utf-8") as handle:
        proofs = {case["id"]: case["status"] for case in json.load(handle)["proof"]["cases"]}
    knocked = {case["about"] for case in VECTORS["knock"] if "knock" in case}
    assert knocked == {name for name, status in proofs.items() if status == "verified"} and len(knocked) >= 2
    refused = {case["refused"] for case in VECTORS["knock"] if "refused" in case}
    assert refused == {"invalid_card", "card_unverified", "card_invalid_proof", "card_expired", "invalid_poke"}


def test_the_file_is_what_the_reference_makes(tmp_path):
    made = tmp_path / "contact_vectors.json"
    done = subprocess.run([sys.executable, "-B", os.path.join(HERE, "make_contact_vectors.py"), str(made)], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    assert made.read_bytes() == RAW, "tests/contact_vectors.json is not what make_contact_vectors.py makes from this source: make it again, and copy it to aamio-js and aamio-php"
    assert RAW.isascii() and b"\r" not in RAW

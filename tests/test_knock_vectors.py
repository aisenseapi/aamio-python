"""A poke on the local network against knock_vectors.json, the file aamio-php and aamio-js are tested against as well.

What make writes from its arguments, byte for byte, and what read makes of a datagram, or why it is no knock: the same
in all three runtimes, since a knock made by one is heard by another. The file is made from the reference here; a
change to any of this is a change to the file, and the other two editions follow it.
"""

import json
import os
import subprocess
import sys

import pytest

from aamio import knock
from aamio.crypto import Keys

HERE = os.path.dirname(os.path.abspath(__file__))

with open(os.path.join(HERE, "knock_vectors.json"), "rb") as handle:
    RAW = handle.read()
VECTORS = json.loads(RAW.decode("utf-8"))
KNOCKER = Keys(bytes.fromhex(VECTORS["seed_hex"]))


def cases(section):
    return pytest.mark.parametrize("case", VECTORS[section], ids=[case.get("about", case.get("text")) for case in VECTORS[section]])


def test_the_numbers_are_the_ones_the_file_names():
    assert (knock.MAGIC, knock.SIGNING_PREFIX.encode("utf-8").hex(), knock.MAX_BYTES, list(knock.FIELDS)) == (
        VECTORS["magic"], VECTORS["signing_prefix_hex"], VECTORS["max_bytes"], VECTORS["fields"])
    assert (knock.TTL_MIN, knock.TTL_MAX, knock.TTL_DEFAULT, knock.TITLE_MOST, knock.TEXT_MOST, knock.MADE_MOST, knock.SKEW) == (
        VECTORS["ttl_min"], VECTORS["ttl_max"], VECTORS["ttl_default"], VECTORS["title_most"], VECTORS["text_most"], VECTORS["made_most"], VECTORS["skew"])
    assert KNOCKER.public == VECTORS["public_key"]


@cases("make")
def test_make(case):
    args = case["args"]
    if "refused" in case:
        with pytest.raises(knock.NotAKnock) as refused:
            knock.make(KNOCKER, args["card"], args["reach"], args["title"], args["text"], args["made_at"], args["ttl"])
        assert refused.value.reason == case["refused"]
    else:
        data = knock.make(KNOCKER, args["card"], args["reach"], args["title"], args["text"], args["made_at"], args["ttl"])
        assert data.hex() == case["datagram_hex"], "the same bytes from the same arguments in every runtime"
        assert knock.read(data) == case["read"]


@cases("read")
def test_read(case):
    data = bytes.fromhex(case["datagram_hex"])
    if "refused" in case:
        with pytest.raises(knock.NotAKnock) as refused:
            knock.read(data)
        assert refused.value.reason == case["refused"]
    else:
        assert knock.read(data) == case["read"]
        assert list(case["read"]) == ["id", "key", "card", "reach", "title", "text", "made_at", "ttl", "expire_at"], "the fields in the order every runtime gives them"


@cases("reach")
def test_reach(case):
    assert knock.reach_of(case["text"]) == case["reach"]


def test_every_reason_is_held_by_a_case():
    reasons = {case["refused"] for section in ("make", "read") for case in VECTORS[section] if "refused" in case}
    assert reasons == {"invalid_title", "invalid_text", "invalid_reach", "invalid_time", "invalid_knock", "too_large", "bad_signature", "not_a_knock"}


def test_the_file_is_what_the_reference_makes(tmp_path):
    made = tmp_path / "knock_vectors.json"
    done = subprocess.run([sys.executable, "-B", os.path.join(HERE, "make_knock_vectors.py"), str(made)], capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    assert made.read_bytes() == RAW, "tests/knock_vectors.json is not what make_knock_vectors.py makes from this source: make it again, and copy it to aamio-js and aamio-php"
    assert RAW.isascii() and b"\r" not in RAW

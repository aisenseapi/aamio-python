"""The card of earshot and qrcast against card_vectors.json, the file aamio-php and aamio-js are tested against as well.

A card heard and a card seen are one thing: the same text from the same input, and the same reading of the same text,
in both add-ons and all three runtimes. The file is made from the reference here; a change to the card is a change to
the file, and the other two editions follow it.
"""

import base64
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))
sys.path.insert(0, os.path.join(HERE, "..", "addons", "earshot", "src"))
sys.path.insert(0, os.path.join(HERE, "..", "addons", "qrcast", "src"))
sys.path.insert(0, os.path.join(HERE, "..", "addons", "discovery", "src"))

from aamio import cards as core_cards  # noqa: E402
from aamio_discovery import card as discovery_card  # noqa: E402
from aamio_earshot import card as earshot_card  # noqa: E402
from aamio_qrcast import card as qrcast_card  # noqa: E402

with open(os.path.join(HERE, "card_vectors.json"), encoding="utf-8") as handle:
    VECTORS = json.load(handle)

# A card heard on the local network is the same card as well (aamio-discovery, from 0.4.0).
CARDS = {"discovery": discovery_card, "earshot": earshot_card, "qrcast": qrcast_card}


@pytest.mark.parametrize("module", sorted(CARDS))
@pytest.mark.parametrize("case", VECTORS["make"], ids=[case["about"] for case in VECTORS["make"]])
def test_make(module, case):
    card = CARDS[module]
    if "card" in case:
        text = card.make(case["address"], case["name"], case["expires"], case["via"], case["key"])
        assert text == case["card"] and len(text.encode("utf-8")) == case["bytes"] <= VECTORS["max_bytes"]
    else:
        with pytest.raises(card.Refused) as refused:
            card.make(case["address"], case["name"], case["expires"], case["via"], case["key"])
        assert refused.value.reason == case["refused"]


@pytest.mark.parametrize("module", sorted(CARDS))
@pytest.mark.parametrize("case", VECTORS["read"], ids=[case["about"] for case in VECTORS["read"]])
def test_read(module, case):
    card = CARDS[module]
    if "card" in case:
        assert card.read(case["text"]) == case["card"]
    else:
        with pytest.raises(card.NotUnderstood) as why:
            card.read(case["text"])
        assert why.value.reason == case["not_understood"]


PROOF = VECTORS["proof"]


@pytest.mark.parametrize("module", sorted(CARDS))
@pytest.mark.parametrize("case", PROOF["cases"], ids=[case["id"] for case in PROOF["cases"]])
def test_check(module, case):
    assert CARDS[module].check(case["card"], case["proof"], case["now"]) == case["status"]


@pytest.mark.parametrize("module", sorted(CARDS))
def test_the_format_is_the_one_the_vectors_name(module):
    card = CARDS[module]
    assert card.SIGNING_INPUT == bytes.fromhex(PROOF["signing_prefix_hex"]) and card.PROOF_PREFIX == PROOF["proof_prefix"]
    assert card.PROOF_BYTES == PROOF["proof_bytes"] == len(card.PROOF_PREFIX) + 86
    proofs = [case["proof"] for case in PROOF["cases"] if case["proof"]]
    assert all(card.is_proof(proof) for proof in proofs)
    # A proof given where the card goes is told apart as one, and is no card.
    assert [case["id"] for case in PROOF["cases"] if card.is_proof(case["card"])] == ["proof_is_not_a_card"]


def test_the_seed_signs_each_card_marked_reissue_into_exactly_its_proof():
    from nacl.signing import SigningKey

    signer = SigningKey(bytes.fromhex(PROOF["seed_hex"]))
    assert base64.urlsafe_b64encode(bytes(signer.verify_key)).decode().rstrip("=") == PROOF["public_key"]
    again = [case for case in PROOF["cases"] if case["reissue"]]
    assert len(again) >= 5
    for case in again:
        signed = signer.sign(bytes.fromhex(PROOF["signing_prefix_hex"]) + case["card"].encode("ascii")).signature
        assert PROOF["proof_prefix"] + base64.urlsafe_b64encode(signed).decode().rstrip("=") == case["proof"], case["id"]


def test_the_proof_vectors_hold_every_status_and_the_encodings_libraries_differ_on():
    statuses = {case["status"] for case in PROOF["cases"]}
    assert statuses == {"invalid_card", "unverified", "invalid_proof", "expired", "verified"}
    ids = {case["id"] for case in PROOF["cases"]}
    assert ids >= {"s_plus_l", "s_plus_8l", "small_order_key_universal", "small_order_key_sign_bit", "noncanonical_key_p_plus_1",
                   "key_off_curve", "small_order_r", "present_empty", "at_expiry", "exact_128_bytes", "129_bytes"}


def test_a_card_reads_the_same_whatever_proof_came_beside_it():
    for module in CARDS.values():
        groups = {}
        for case in PROOF["cases"]:
            if case["legacy_group"] is not None:
                groups.setdefault(case["legacy_group"], set()).add(case["card"])
        assert groups and all(len(cards) == 1 for cards in groups.values()), "a group is one card with several proofs"
        for (text,) in groups.values():
            assert module.read(text)["key"] == PROOF["public_key"]


def test_the_vectors_cover_where_a_medium_is_reached_both_ways():
    made = [case["card"] for case in VECTORS["make"] if "card" in case]
    assert any("v=bt:00:00:5E:00:53:01" in text for text in made) and any("v=lan:192.168.2.22:47474,internet" in text for text in made)
    assert {case.get("refused") for case in VECTORS["make"]} >= {"invalid_via", "key_needed", "card_too_long", "invalid_key", "a_key_not_a_public_key"}
    assert max(case["bytes"] for case in VECTORS["make"] if "card" in case) == VECTORS["max_bytes"] == 128


# The core reads a card too, for poke send --card: by the same rules, held to the same file.
@pytest.mark.parametrize("case", VECTORS["read"], ids=[case["about"] for case in VECTORS["read"]])
def test_the_core_reads_a_card_as_the_add_ons_do(case):
    if "card" in case:
        assert core_cards.read(case["text"]) == case["card"]
    else:
        with pytest.raises(core_cards.NotUnderstood) as why:
            core_cards.read(case["text"])
        assert why.value.reason == case["not_understood"]


@pytest.mark.parametrize("case", PROOF["cases"], ids=[case["id"] for case in PROOF["cases"]])
def test_the_core_checks_a_card_and_its_proof_as_the_add_ons_do(case):
    assert core_cards.check(case["card"], case["proof"], case["now"]) == case["status"]


def test_the_core_names_the_format_the_vectors_name():
    assert core_cards.SIGNING_INPUT.encode("ascii") == bytes.fromhex(PROOF["signing_prefix_hex"]) and core_cards.PROOF_PREFIX == PROOF["proof_prefix"]
    assert core_cards.PROOF_BYTES == PROOF["proof_bytes"] == len(core_cards.PROOF_PREFIX) + 86 and core_cards.MAX_BYTES == VECTORS["max_bytes"]
    assert [case["id"] for case in PROOF["cases"] if core_cards.is_proof(case["card"])] == ["proof_is_not_a_card"]

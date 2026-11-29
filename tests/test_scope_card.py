"""The signed card of a scope made here: aamio scope card and aamio_scope_card (cards.py, Runtime.scope_card).

Everything on the card comes from the home: the scope's write address, the home's public key, an end, and where this
machine's transport for each medium asked for is reached. A caller gives names and media alone, so nothing it says
can have the key sign somebody else's address or route. The proof is format 1 of card_vectors.json, and both card
add-ons check it.
"""

import base64
import io
import json
import os
import sys
import time
from contextlib import redirect_stdout
from types import SimpleNamespace

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))
sys.path.insert(0, os.path.join(HERE, "..", "addons", "earshot", "src"))
sys.path.insert(0, os.path.join(HERE, "..", "addons", "qrcast", "src"))

from aamio import cards  # noqa: E402
from aamio.cli import main  # noqa: E402
from aamio.crypto import Keys  # noqa: E402
from aamio.mcp_server import TOOLS, dispatch  # noqa: E402
from aamio.runtime import Runtime  # noqa: E402
from aamio_earshot import card as earshot_card  # noqa: E402
from aamio_qrcast import card as qrcast_card  # noqa: E402

NOWHERE = "http://127.0.0.1:9"
NOW = 1_900_000_000
with open(os.path.join(HERE, "card_vectors.json"), encoding="utf-8") as handle:
    PROOF = json.load(handle)["proof"]


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW)
    made = Runtime(home=str(tmp_path / "home"), host=NOWHERE, archive=False)
    yield made
    made.close()


def transports(runtime, monkeypatch, media=(), here=()):
    """This machine's transports as the core finds them: their media, and where each says it is reached."""
    service = SimpleNamespace(media_for_addons=lambda: list(media), here_for_addons=lambda: list(here))
    monkeypatch.setattr(runtime, "transport_service", lambda: service)


def stored(runtime):
    with open(os.path.join(runtime.home, "scopes.json"), encoding="utf-8") as handle:
        return json.load(handle)


def test_a_scope_made_here_says_so_in_the_file_and_one_added_does_not(runtime):
    made = runtime.scope_new("stue")
    assert made == {"name": "stue", "address": made["address"], "can_read": True}, "what a caller sees is as before"
    runtime.scope_add("theirs", address="2o3wek6doqhqatib63vj")
    entries = {entry["name"]: entry for entry in stored(runtime)}
    assert entries["stue"]["made_here"] is True and "made_here" not in entries["theirs"]


def test_the_card_is_the_homes_own_and_its_proof_holds_in_both_readers(runtime):
    address = runtime.scope_new("stue")["address"]
    signed = runtime.scope_card("stue", "stue-tv", 600)
    assert signed["card"] == "aamio:scope/%s?n=stue-tv&t=%d&k=%s" % (address, NOW + 600, runtime.keys.public)
    assert signed["key"] == runtime.keys.public and signed["expires_at"] == NOW + 600 and signed["bytes"] == len(signed["card"])
    assert signed["proof"].startswith(cards.PROOF_PREFIX) and len(signed["proof"]) == 105
    for reader in (qrcast_card, earshot_card):
        assert reader.check(signed["card"], signed["proof"], NOW) == "verified"
        assert reader.check(signed["card"], signed["proof"], NOW + 600) == "expired"
        assert reader.read(signed["card"])["key"] == runtime.keys.public
    assert runtime.scope_card("stue")["card"] == "aamio:scope/%s?t=%d&k=%s" % (address, NOW + 3600, runtime.keys.public), "an hour without valid_for"


def test_the_proof_is_format_1_byte_for_byte():
    valid = next(case for case in PROOF["cases"] if case["id"] == "valid")
    keys = Keys(bytes.fromhex(PROOF["seed_hex"]))
    assert keys.public == PROOF["public_key"]
    assert cards.proof(keys, valid["card"]) == valid["proof"]
    assert cards.SIGNING_INPUT.encode("utf-8") == bytes.fromhex(PROOF["signing_prefix_hex"]) and cards.PROOF_PREFIX == PROOF["proof_prefix"]


def test_each_medium_gets_where_its_transport_is_reached_and_internet_alone_adds_nothing(runtime, monkeypatch):
    runtime.scope_new("stue")
    transports(runtime, monkeypatch, media=[{"transport": "lan", "medium": "lan"}, {"transport": "earshot-link", "medium": "sound"}],
               here=[{"transport": "lan", "medium": "lan", "here": ["lan:192.168.2.22:47474"], "at": NOW},
                     {"transport": "earshot-link", "medium": "sound", "here": [], "at": NOW}])
    card = runtime.scope_card("stue", via=["lan", "sound"])["card"]
    assert "&v=lan:192.168.2.22:47474,sound&k=" in card, "lan where it is reached, sound alone, as its transport gives no address"
    assert runtime.scope_card("stue", via="sound,internet")["card"].count("&v=sound,internet&") == 1, "a text with commas on the command line"
    assert "&v=" not in runtime.scope_card("stue", via=["internet"])["card"]


@pytest.mark.parametrize("setup, call, code", [
    (None, lambda rt: rt.scope_card("nobody"), "unknown_scope"),
    (lambda rt: rt.scope_add("posts", address="2o3wek6doqhqatib63vj"), lambda rt: rt.scope_card("posts"), "scope_not_made_here"),
    (lambda rt: rt.scope_add("shared", key="aamioscopevector0000000000"), lambda rt: rt.scope_card("shared"), "scope_not_made_here"),
    ("stue", lambda rt: rt.scope_card("stue", valid_for=0), "invalid_valid_for"),
    ("stue", lambda rt: rt.scope_card("stue", valid_for=59), "invalid_valid_for"),
    ("stue", lambda rt: rt.scope_card("stue", valid_for=86401), "invalid_valid_for"),
    ("stue", lambda rt: rt.scope_card("stue", valid_for=True), "invalid_valid_for"),
    ("stue", lambda rt: rt.scope_card("stue", "æ"), "invalid_name"),
    ("stue", lambda rt: rt.scope_card("stue", "x" * 33), "invalid_name"),
    ("stue", lambda rt: rt.scope_card("stue", via=["lan:10.0.0.9:47474"]), "invalid_via"),
    ("stue", lambda rt: rt.scope_card("stue", via=["lan", "bt", "sound", "internet"]), "invalid_via"),
    ("stue", lambda rt: rt.scope_card("stue", via=["lan", "lan"]), "invalid_via"),
    ("stue", lambda rt: rt.scope_card("stue", via=["LAN"]), "invalid_via"),
    ("stue", lambda rt: rt.scope_card("stue", via=["bt"]), "medium_not_here"),
], ids=["unknown", "added by address", "added with its key", "no end", "too short", "too long", "a boolean", "not ascii", "name too long",
        "an address given", "four media", "twice", "upper case", "no transport for it"])
def test_what_is_not_the_homes_own_is_never_signed(runtime, setup, call, code):
    if setup == "stue":
        runtime.scope_new("stue")
    elif setup is not None:
        setup(runtime)
    with pytest.raises((ValueError, LookupError)) as refused:
        call(runtime)
    assert getattr(refused.value, "error_code", None) == code


def test_a_scope_made_before_made_here_was_kept_is_not_signed(runtime):
    runtime.scope_new("old")
    entries = stored(runtime)
    del entries[0]["made_here"]
    with open(os.path.join(runtime.home, "scopes.json"), "w", encoding="utf-8") as handle:
        json.dump(entries, handle)
    home = runtime.home
    runtime.close()
    again = Runtime(home=home, host=NOWHERE, archive=False)
    try:
        assert again.scope_list() == [{"name": "old", "address": entries[0]["address"], "can_read": True}]
        with pytest.raises(ValueError) as refused:
            again.scope_card("old")
        assert refused.value.error_code == "scope_not_made_here"
    finally:
        again.close()


def test_a_card_over_128_bytes_is_refused(runtime, monkeypatch):
    runtime.scope_new("stue")
    transports(runtime, monkeypatch, media=[{"transport": "lan", "medium": "lan"}],
               here=[{"transport": "lan", "medium": "lan", "here": ["lan:192.168.100.200:47474"], "at": NOW}])
    with pytest.raises(ValueError) as refused:
        runtime.scope_card("stue", "n" * 32, via=["lan", "internet"])
    assert refused.value.error_code == "card_too_long"


def test_the_command_line_prints_the_card_and_its_proof(runtime, capsys):
    runtime.scope_new("stue")
    home = runtime.home
    runtime.close()
    code = main(["--home", home, "scope", "card", "stue", "--name", "stue-tv", "--valid-for", "120"])
    said = json.loads(capsys.readouterr().out)
    assert code in (0, None) and said["scope"] == "stue" and qrcast_card.check(said["card"], said["proof"], NOW) == "verified"
    assert "n=stue-tv&t=%d&" % (NOW + 120) in said["card"]
    assert main(["--home", home, "scope", "card", "stue", "--valid-for", "0"]) == 1, "as the core says every value it turns down"
    assert json.loads(capsys.readouterr().out)["error_code"] == "invalid_valid_for"


def test_over_mcp_the_tool_signs_and_a_refusal_is_an_error(runtime):
    tool = next(item for item in TOOLS if item["name"] == "aamio_scope_card")
    assert tool["inputSchema"]["required"] == ["scope"] and set(tool["inputSchema"]["properties"]) == {"scope", "name", "valid_for", "via"}
    runtime.scope_new("stue")
    signed = dispatch(runtime, "aamio_scope_card", {"scope": "stue", "via": ["internet"]})
    assert signed["isError"] is False and earshot_card.check(signed["structuredContent"]["card"], signed["structuredContent"]["proof"], NOW) == "verified"
    refused = dispatch(runtime, "aamio_scope_card", {"scope": "stue", "valid_for": 0})
    assert refused["isError"] is True and "invalid_valid_for" in json.dumps(refused)

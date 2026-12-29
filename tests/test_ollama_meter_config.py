"""Metering is opt-in for established contacts. Never turn a misspelt quota into unlimited access."""

from dataclasses import FrozenInstanceError
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "programs" / "ollama" / "src")]

from aamio.crypto import Keys
from aamio_ollama.config import MAX_TOKENS, Customer, ConfigError, load, parse

KEY, OTHER = (Keys(bytes([n]) * 32).public for n in (1, 2))


def settings(**values):
    data = {"home": "local", "model": "tiny:1b", "allowed_keys": [KEY, OTHER], "metering": {"enabled": True}}
    return {**data, **values}


def customer(**values):
    return {"name": "Field team", "key": KEY, **values}


def test_default_off_and_usage_only_leave_public_limits_unchanged():
    off = parse({"home": "h", "model": "m", "open": True})
    assert not off.metering and not off.receipts and not off.customers
    on = parse(settings(open=True, poke=True))
    assert on.metering and not on.receipts and not on.customers
    assert (on.open_daily_per_key, on.open_daily_total) == (off.open_daily_per_key, off.open_daily_total)
    assert not on.allow_https


def test_read_toml_with_two_independent_frozen_rules(tmp_path):
    path = tmp_path / "partner.toml"
    path.write_text(f"""
home = "private"
model = "tiny:1b"
allowed_keys = ["{KEY}", "{OTHER}"]

[metering]
enabled = true
receipts = true

[[customers]]
name = "Verkstedet"
key = "{KEY}"
input_tokens = 0
output_tokens = {MAX_TOKENS}
models = ["tiny:1b"]

[[customers]]
name = "Feltteamet Øst"
key = "{OTHER}"
daily_questions = 100
""", encoding="utf-8")
    cfg = load(path)
    assert cfg.metering and cfg.receipts
    assert cfg.customers == (Customer("Verkstedet", KEY, 0, MAX_TOKENS, models=("tiny:1b",)),
                             Customer("Feltteamet Øst", OTHER, daily_questions=100))
    with pytest.raises(FrozenInstanceError):
        cfg.customers[0].input_tokens = 1
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("values,problem", [
    ({"metering": True}, "metering is a table"),
    ({"metering": {"enable": True}}, "metering.enable is not"),
    ({"metering": {"enabled": 1}}, "metering.enabled is true or false"),
    ({"metering": {"receipts": "true"}}, "metering.receipts is true or false"),
    ({"metering": {"receipts": True}}, "require metering.enabled"),
    ({"metering": {}, "customers": [customer()]}, "require metering.enabled"),
    ({"metering": {"enabled": False}, "customers": [customer()]}, "require metering.enabled"),
    ({"customers": customer()}, "array of"),
    ({"customers": [False]}, "is a table"),
    ({"customers": [{"name": "X"}]}, "must be in allowed_keys"),
    ({"customers": [{"key": KEY}]}, "printable"),
    ({"customers": [customer(key=OTHER)], "allowed_keys": [KEY]}, "must be in allowed_keys"),
    ({"allowed_keys": [[]]}, "not an aamio key"),
    ({"allowed_keys": []}, "requires fixed partners"),
    ({"allowed_keys": ["B" * 43]}, "canonical"),
    ({"customers": [customer(), customer(name="Other")]}, "already has a customer"),
    ({"customers": [customer(), customer(name="FIELD TEAM", key=OTHER)]}, "name must be unique"),
    ({"model": "cloud-only:cloud"}, "local answer models"),
    ({"model": "q" * 257}, "at most 256 bytes"),
    ({"model": "ā" * 129}, "at most 256 bytes"),
    ({"model": "bad\x1b[31mname"}, "printable"),
])
def test_bad_meter_settings(values, problem):
    with pytest.raises(ConfigError, match=problem):
        parse(settings(**values))


@pytest.mark.parametrize("fields,problem", [
    ({"name": " "}, "not empty"),
    ({"name": "-x"}, "printable"),
    ({"name": "A" * 43}, "public key"),
    ({"name": "x\ny"}, "printable"),
    ({"name": "x" * 81}, "printable"),
    ({"input_tokens": True}, "input_tokens is a whole number"),
    ({"input_tokens": 1.0}, "input_tokens is a whole number"),
    ({"output_tokens": -1}, "output_tokens is from"),
    ({"output_tokens": MAX_TOKENS + 1}, "output_tokens is from"),
    ({"output_token": 2}, "output_token is not a setting"),
    ({"daily_questions": 0}, "daily_questions is from"),
    ({"daily_questions": 10_000_001}, "daily_questions is from"),
    ({"models": []}, "configured answer models"),
    ({"models": "tiny:1b"}, "configured answer models"),
    ({"models": ["tiny:1b", "tiny:1b"]}, "names a model twice"),
    ({"models": ["tiny:1b", []]}, "configured answer models"),
    ({"models": ["other"]}, "configured answer models"),
])
def test_customer_mistakes_are_identified_at_the_row(fields, problem):
    with pytest.raises(ConfigError) as error:
        parse(settings(customers=[customer(**fields)]))
    assert any("customers[0]" in line and problem in line for line in error.value.problems)


def test_models_are_answer_models_on_enabled_profiles_only():
    raw = settings(router={"enabled": True, "model": "router", "fallback": "short"},
                   profiles={"short": {"description": "short", "model": "one"},
                             "long": {"description": "long", "model": "two"}})
    raw["customers"] = [customer(models=["one", "two"])]
    assert parse(raw).customers[0].models == ("one", "two")
    for name in ("router", "tiny:1b", "short"):
        with pytest.raises(ConfigError, match="configured answer models"):
            parse(dict(raw, customers=[customer(models=[name])]))
    raw["router"]["enabled"] = False
    with pytest.raises(ConfigError, match="configured answer models"):
        parse(raw)

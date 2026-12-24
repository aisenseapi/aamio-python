"""aamio-ollama's configuration (programs/ollama, config.py): every key checked, and an unknown one refused.

A misspelt limit must never fall back to its default without a word, so every problem in a file is said at once.
"""

import os
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio.crypto import Keys
from aamio_ollama.config import DEFAULT_SYSTEM, ConfigError, load, parse

KEY = Keys(bytes(range(32))).public


def test_the_least_a_configuration_needs_and_its_defaults(tmp_path):
    config = parse({"home": str(tmp_path / "partner"), "model": "gemma3:1b"})
    assert config.allowed_keys == () and config.allow_https is False and config.host is None
    assert config.system == DEFAULT_SYSTEM and config.ollama_port == 11434 and config.max_pending == 16 and config.max_pending_per_peer == 2
    assert config.jobs_path == os.path.join(str(tmp_path / "partner"), "ollama", "jobs.sqlite3")


def test_the_default_instruction_is_the_one_that_was_measured_and_the_one_the_readme_shows():
    """The words decide what a model answers, so a change to them is measured on real models first."""
    assert DEFAULT_SYSTEM == ("Answer briefly and correctly, in the language of the question. When the question gives facts, "
                              "answer from them. If you cannot know the answer, say so.")
    readme = (ROOT / "programs" / "ollama" / "README.md").read_text(encoding="utf-8")
    shown = " ".join(line[2:] for line in readme.split("### The default instruction")[1].split("##")[0].splitlines() if line.startswith("> "))
    assert shown == DEFAULT_SYSTEM


def test_a_file_is_read_and_a_relative_home_is_taken_from_where_the_file_is(tmp_path):
    path = tmp_path / "conf" / "partner.toml"
    path.parent.mkdir()
    path.write_text('home = "../partner-home"\nmodel = "gemma3:1b"\nallowed_keys = ["%s"]\ntemperature = 0\nkeep_alive = -1\n' % KEY, encoding="utf-8")
    config = load(str(path))
    assert config.home == str(tmp_path / "partner-home") and config.allowed_keys == (KEY,)
    assert config.temperature == 0.0 and isinstance(config.temperature, float) and config.keep_alive == -1


@pytest.mark.parametrize("raw, said", [
    ({"model": "m"}, "home is needed"),
    ({"home": "h"}, "model is needed"),
    ({"home": "h", "model": "m", "max_pendng": 4}, "max_pendng is not a setting"),
    ({"home": "h", "model": "m", "max_pending": True}, "max_pending is a whole number"),
    ({"home": "h", "model": "m", "max_pending": "16"}, "max_pending is a whole number"),
    ({"home": "h", "model": "m", "max_pending": 2.5}, "max_pending is a whole number"),
    ({"home": "h", "model": "m", "max_pending": 0}, "max_pending is from 1 to 1000"),
    ({"home": "h", "model": "m", "temperature": 3}, "temperature is from 0.0 to 2.0"),
    ({"home": "h", "model": "m", "allow_https": "yes"}, "allow_https is true or false"),
    ({"home": "h", "model": "m", "allowed_keys": "x"}, "allowed_keys is a list of keys"),
    ({"home": "h", "model": "m", "allowed_keys": ["not a key"]}, "which is not an aamio key"),
    ({"home": "h", "model": "m", "allowed_keys": [KEY, KEY]}, "names a key twice"),
    ({"home": "h", "model": "m", "max_pending": 2, "max_pending_per_peer": 3}, "max_pending_per_peer is at most max_pending"),
    ({"home": "h", "model": "m", "host": "aamio.at"}, "host is the address of an aamio service"),
    ({"home": "h", "model": "m", "board": "board.aamio.at"}, "board is the address of an aamio board"),
    ({"home": "h", "model": "m", "board": 7}, "board is a text that is not empty"),
    ({"home": "h", "model": " "}, "model is a text that is not empty"),
    ({"home": "h", "model": "m", "keep_alive": True}, "keep_alive is a duration"),
])
def test_each_problem_is_said(raw, said):
    with pytest.raises(ConfigError) as raised:
        parse(raw)
    assert any(said in problem for problem in raised.value.problems), raised.value.problems


def test_every_problem_in_a_file_is_said_at_once(tmp_path):
    path = tmp_path / "partner.toml"
    path.write_text('model = 3\nsend_wait = 0\nunknown = 1\n', encoding="utf-8")
    with pytest.raises(ConfigError) as raised:
        load(str(path))
    assert len(raised.value.problems) == 4, raised.value.problems


def test_a_file_that_is_not_toml_or_not_there_is_said(tmp_path):
    path = tmp_path / "partner.toml"
    path.write_text("home = \n", encoding="utf-8")
    with pytest.raises(ConfigError, match="not TOML"):
        load(str(path))
    with pytest.raises(ConfigError, match="could not be read"):
        load(str(tmp_path / "missing.toml"))


# ------------------------------------------------------------------ the open mode

from aamio_ollama.config import DEFAULT_GREETING


def test_the_open_mode_is_off_until_it_is_asked_for_and_its_numbers_have_defaults(tmp_path):
    config = parse({"home": str(tmp_path / "partner"), "model": "gemma3:1b"})
    assert config.open is False and config.poke is False
    assert (config.open_daily_per_key, config.open_daily_total, config.open_gate_bits, config.open_work_bits) == (30, 1000, 16, 16)
    assert config.poke_greeting == DEFAULT_GREETING and "language model" in DEFAULT_GREETING and "reply_to" in DEFAULT_GREETING


def test_an_open_partner_with_pokes_and_its_own_numbers_and_words(tmp_path):
    config = parse({"home": str(tmp_path / "partner"), "model": "gemma3:1b", "allow_https": True, "open": True, "poke": True,
                    "open_daily_per_key": 5, "open_daily_total": 200, "open_gate_bits": 18, "open_work_bits": 0, "poke_greeting": "  Hei. Dette er en språkmodell.  "})
    assert config.open and config.poke and config.allowed_keys == ()
    assert (config.open_daily_per_key, config.open_daily_total, config.open_gate_bits, config.open_work_bits) == (5, 200, 18, 0)
    assert config.poke_greeting == "Hei. Dette er en språkmodell."


def test_the_open_mode_does_not_change_how_partners_are_answered(tmp_path):
    """open is what says that keys nobody listed are answered over the service. allow_https is the partners' own."""
    config = parse({"home": str(tmp_path / "partner"), "model": "gemma3:1b", "open": True})
    assert config.open is True and config.allow_https is False


@pytest.mark.parametrize("values, problem", [
    ({"allow_https": True, "poke": True}, "poke answers whoever pokes this partner, and they are keys nobody listed, so it needs open = true beside it"),
    ({"open": "yes"}, "open is true or false"),
    ({"poke": 1}, "poke is true or false"),
    ({"open_daily_per_key": 0}, "open_daily_per_key is from 1 to 100000"),
    ({"open_daily_total": 2.5}, "open_daily_total is a whole number"),
    ({"open_daily_per_key": 50, "open_daily_total": 49}, "open_daily_per_key is at most open_daily_total"),
    ({"open_gate_bits": 25}, "open_gate_bits is from 0 to 24"),
    ({"open_work_bits": -1}, "open_work_bits is from 0 to 24"),
    ({"open_work_bits": True}, "open_work_bits is a whole number"),
    ({"poke_greeting": ""}, "poke_greeting is a text that is not empty"),
    ({"poke_greeting": "x" * 1001}, "poke_greeting is at most 1000 bytes"),
    ({"open_daily": 5}, "open_daily is not a setting this version knows"),
])
def test_each_setting_of_the_open_mode_is_checked_and_said(tmp_path, values, problem):
    with pytest.raises(ConfigError) as caught:
        parse(dict({"home": str(tmp_path / "partner"), "model": "gemma3:1b"}, **values))
    assert any(problem in said for said in caught.value.problems), caught.value.problems

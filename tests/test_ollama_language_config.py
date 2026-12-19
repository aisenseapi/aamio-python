"""Opt-in translation and intent verification for any operator's document profiles."""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio_ollama.config import ConfigError, load, parse


def settings():
    return dict(home="worker", model="local",
                router=dict(enabled=True, model="selector", fallback="general"),
                profiles=dict(general=dict(description="General questions"),
                              maps=dict(description="Map help", knowledge="atlas")),
                knowledge=dict(atlas=dict(database="atlas.db", sources=["maps.md"])))


def test_defaults_preserve_plain_profiles_and_the_single_model():
    raw = settings()
    cfg = parse(raw)
    assert cfg.knowledge[0].languages == ()
    assert all(p.translate_via == "off" and p.verify_intent is False for p in cfg.profiles)
    cfg = parse(dict(home="worker", model="local", default_knowledge="atlas", knowledge=raw["knowledge"]))
    assert cfg.router is None and cfg.profiles == ()
    assert cfg.active_knowledge[0].languages == ()


def test_language_and_intent_options_are_independent_and_the_router_can_be_disabled(tmp_path):
    path = tmp_path / "partner.toml"
    path.write_text('''home = "worker"
model = "local"
[router]
enabled = false
fallback = "general"
[profiles.general]
description = "General"
[profiles.maps]
description = "Map help"
knowledge = "atlas"
translate_via = "no"
verify_intent = false
[knowledge.atlas]
database = "atlas.db"
sources = ["maps.md"]
languages = ["nb", "fr"]
[profiles.hikes]
description = "Trail guide"
knowledge = "trails"
translate_via = "off"
verify_intent = true
[knowledge.trails]
database = "trails.db"
sources = ["trails.md"]
keywords = ["Trail guide"]
''', encoding="utf-8")
    cfg = load(path)
    _, maps, hikes = cfg.profiles
    assert cfg.active_knowledge == ()
    assert cfg.knowledge[0].languages == ("nb", "fr")
    assert maps.translate_via == "nb" and maps.verify_intent is False
    assert hikes.translate_via == "off" and hikes.verify_intent is True
    assert list(tmp_path.iterdir()) == [path]


def test_alias_in_collection_and_both_options_on_the_same_profile():
    raw = settings()
    raw["knowledge"]["atlas"].update(languages=["fr", "no"], keywords=["Map help"])
    raw["profiles"]["maps"].update(translate_via="nb", verify_intent=True)
    cfg = parse(raw)
    assert cfg.active_knowledge[0].languages == ("fr", "nb")
    assert cfg.profiles[1].translate_via == "nb" and cfg.profiles[1].verify_intent


@pytest.mark.parametrize("languages", ["en", True, {}, [], ["en", "en"], ["nb", "no"], ["no", "nb"],
                                       ["off"], ["EN"], ["en "], ["en-US"], [""], ["øx"], [False], [[]]])
def test_languages_accepts_only_a_non_empty_list_of_distinct_codes(languages):
    raw = settings()
    raw["knowledge"]["atlas"]["languages"] = languages
    with pytest.raises(ConfigError, match="knowledge.atlas.languages"):
        parse(raw)


@pytest.mark.parametrize("via", ["", "OFF", "EN", " en", "en ", "en-GB", "eng", "øx", 1, False, [], {}])
def test_translation_rejects_malformed_pivots(via):
    raw = settings()
    raw["knowledge"]["atlas"].update(languages=["en"])
    raw["profiles"]["maps"].update(translate_via=via)
    with pytest.raises(ConfigError, match="profiles.maps.translate_via"):
        parse(raw)


def test_translation_requires_a_declared_language_on_the_bound_index():
    raw = settings()
    raw["knowledge"]["unrelated"] = dict(database="news.db", sources=["news.md"], languages=["fr"])
    raw["profiles"]["maps"].update(translate_via="fr")
    for index in ({}, {"languages": ["en"]}):
        raw["knowledge"]["atlas"].update(index)
        with pytest.raises(ConfigError, match="profiles.maps.translate_via.*knowledge.atlas.languages"):
            parse(raw)


@pytest.mark.parametrize("key,value", [("translate_via", "en"), ("translate_via", "off"),
                                       ("verify_intent", True), ("verify_intent", False)])
def test_options_require_a_knowledge_profile_even_without_any_index(key, value):
    raw = settings()
    del raw["knowledge"], raw["profiles"]["maps"]["knowledge"]
    raw["profiles"]["maps"][key] = value
    with pytest.raises(ConfigError, match="profiles.maps." + key):
        parse(raw)


@pytest.mark.parametrize("value", [1, 0, "true", [], {}])
def test_verify_intent_must_be_boolean(value):
    raw = settings()
    raw["knowledge"]["atlas"].update(keywords=["Maps"])
    raw["profiles"]["maps"].update(verify_intent=value)
    with pytest.raises(ConfigError, match="profiles.maps.verify_intent"):
        parse(raw)


def test_intent_verification_needs_keywords_and_cannot_be_the_fallback():
    raw = settings()
    raw["router"]["fallback"] = "maps"
    raw["knowledge"]["atlas"].update(keywords=[])
    raw["profiles"]["maps"].update(verify_intent=True)
    with pytest.raises(ConfigError) as error:
        parse(raw)
    assert "router.fallback" in str(error.value) and "knowledge.atlas.keywords" in str(error.value)


def test_intent_keywords_are_unique_across_enabled_profiles_only():
    raw = settings()
    raw["knowledge"]["atlas"].update(keywords=["Straße"])
    raw["profiles"]["maps"].update(verify_intent=True)
    raw["knowledge"]["road"] = dict(database="road.db", sources=["road.md"], keywords=[" STRASSE "])
    raw["profiles"]["guide"] = dict(description="Road guide", knowledge="road")
    parse(raw)
    raw["profiles"]["guide"]["verify_intent"] = True
    with pytest.raises(ConfigError, match="profiles.guide.verify_intent.*profiles.maps"):
        parse(raw)
    raw["knowledge"]["road"]["keywords"] = ["Route"]
    parse(raw)

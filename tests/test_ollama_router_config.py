"""The optional local router and its answer profiles in aamio-ollama's TOML file."""

import pathlib
import sys
from dataclasses import FrozenInstanceError

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio_ollama.config import ConfigError, Instance, Profile, Router, load, parse


def settings():
    return {"home": "partner", "model": "answer",
            "router": {"enabled": True, "model": "choose", "fallback": "short"},
            "profiles": {"short": {"description": "Simple questions"}, "long": {"description": "Harder questions"}}}


def test_the_router_is_opt_in_and_can_be_switched_off_with_the_profiles_in_place():
    base = {"home": "partner", "model": "answer"}
    config = parse(base)
    assert config.router is None and config.profiles == () and config.instances == ()
    assert parse(dict(base, router={})).router.enabled is False
    raw = settings()
    raw["router"]["enabled"] = False
    disabled = parse(raw)
    assert disabled.router.enabled is False and len(disabled.profiles) == 2
    assert disabled.profiles[0] == Profile("short", "Simple questions", "answer", None, 160, (11434,), 1)
    with pytest.raises(FrozenInstanceError):
        disabled.router.enabled = True
    with pytest.raises(FrozenInstanceError):
        disabled.profiles[0].model = "other"


def test_a_toml_file_keeps_profile_order_inherits_answer_settings_and_allows_overrides(tmp_path):
    path = tmp_path / "partner.toml"
    path.write_text("""
home = "partner"
model = "answer"
think = true
num_predict = 256
model_parallel = 2
ollama_port = 11435

[router]
enabled = true
model = "choose"
fallback = "short"

[profiles.short]
description = " Short answers "

[profiles.deep_2-x]
description = "Maths"
model = "reason"
think = false
num_predict = 8192
max_parallel = 32
ollama_ports = [11438, 11437]

[profiles.code]
description = "Programming"
ollama_port = 11439
""", encoding="utf-8")
    config = load(str(path))
    assert config.router == Router(True, "choose", 11436, 1000, "short", 4)
    assert config.profiles == (
        Profile("short", "Short answers", "answer", True, 256, (11435,), 2),
        Profile("deep_2-x", "Maths", "reason", False, 8192, (11438, 11437), 32),
        Profile("code", "Programming", "answer", True, 256, (11439,), 2),
    )


@pytest.mark.parametrize("port, timeout, parallel", [(1, 50, 1), (65535, 5000, 32)])
def test_router_limits_are_inclusive(port, timeout, parallel):
    raw = settings()
    raw["router"].update(ollama_port=port, timeout_ms=timeout, max_parallel=parallel)
    raw["profiles"].update({"p%d" % i: {"description": "ø" * 256} for i in range(23)})
    raw["profiles"]["x" * 32] = {"description": "Last"}
    config = parse(raw)
    assert config.router == Router(True, "choose", port, timeout, "short", parallel)
    assert len(config.profiles) == 26


def test_instruction_and_answer_settings_from_toml(tmp_path):
    path = tmp_path / "partner.toml"
    path.write_text("""
home = "home"
model = "gemma"
temperature = 0.8
max_answer_bytes = 4000

[router]
enabled = true
model = "selector"
fallback = "short"
instructions = "Choose by complexity."

[profiles.short]
description = "Direct answers"
system = "  Keep indentation.  "
temperature = 0
max_answer_bytes = 16

[profiles.long]
description = "Detailed work"
""", encoding="utf-8")
    cfg = load(str(path))
    short, long = cfg.profiles
    assert cfg.router.instructions == "Choose by complexity."
    assert short.generation(cfg) == ("  Keep indentation.  ", 0.0)
    assert short.max_answer_bytes == 16
    assert long.generation(cfg) == (cfg.system, 0.8)
    assert long.max_answer_bytes is None


@pytest.mark.parametrize("key, value", [
    ("instructions", " "), ("instructions", 0), ("instructions", ["text"]),
    ("enabled", 1), ("enabled", "yes"), ("model", ""), ("model", "m:cloud"), ("model", "m:7b-CLOUD"),
    ("fallback", "other"), ("fallback", []), ("ollama_port", 0), ("ollama_port", 65536), ("ollama_port", True),
    ("timeout_ms", 49), ("timeout_ms", 5001), ("timeout_ms", 100.0), ("timeout_ms", False),
    ("max_parallel", 0), ("max_parallel", 33), ("max_parallel", True), ("timeot_ms", 100),
])
def test_bad_router_settings_are_named(key, value):
    raw = settings()
    raw["router"][key] = value
    with pytest.raises(ConfigError) as error:
        parse(raw)
    assert "router." + key in str(error.value)


@pytest.mark.parametrize("key, value", [
    ("system", ""), ("system", False), ("temperature", True), ("temperature", -0.01),
    ("temperature", 2.1), ("temperature", float("nan")), ("max_answer_bytes", True),
    ("max_answer_bytes", 15), ("max_answer_bytes", 65001), ("max_answer_bytes", 42.5),
    ("description", " "), ("description", 42), ("description", "ø" * 256 + "!"),
    ("model", " "), ("model", "m:cloud"), ("model", "m:12b-cloud"), ("think", 0),
    ("num_predict", 0), ("num_predict", 8193), ("num_predict", True),
    ("ollama_port", -1), ("ollama_port", True), ("ollama_ports", []), ("ollama_ports", 11434),
    ("ollama_ports", [65536]), ("ollama_ports", [1, 1]), ("ollama_ports", [True]), ("ollama_ports", [{}]),
    ("max_parallel", 0), ("max_parallel", 33), ("max_parallel", True), ("max_paralel", 4),
])
def test_bad_profile_settings_are_named(key, value):
    raw = settings()
    raw["profiles"]["long"][key] = value
    with pytest.raises(ConfigError) as error:
        parse(raw)
    assert "profiles.long." + key in str(error.value)


@pytest.mark.parametrize("name", ["", "two words", "Upper", "0", "_short", "ø", "a" * 33])
def test_profile_names_are_short_plain_identifiers(name):
    raw = settings()
    raw["profiles"][name] = raw["profiles"].pop("long")
    with pytest.raises(ConfigError, match="name matching"):
        parse(raw)


def test_profiles_need_a_router_and_an_enabled_router_needs_two_to_twenty_six_choices():
    raw = settings()
    del raw["router"]
    with pytest.raises(ConfigError, match="profiles needs"):
        parse(raw)
    for count in (0, 1, 27):
        raw = settings()
        raw["profiles"] = {"p%d" % i: {"description": "Simple questions"} for i in range(count)}
        raw["router"]["fallback"] = "p0"
        with pytest.raises(ConfigError, match="2 to 26"):
            parse(raw)


def test_reports_missing_fields_and_conflicting_ports_alongside_top_level_problems():
    raw = settings()
    raw["router"] = {"enabled": True}
    raw["profiles"]["short"] = {"ollama_port": 11435, "ollama_ports": [11434]}
    raw["model"] = "answer:cloud"
    raw["max_pending"] = False
    with pytest.raises(ConfigError) as error:
        parse(raw)
    for key in ("max_pending", "router.model", "router.fallback", "profiles.short.description",
                "profiles.short takes either", "profiles.long.model"):
        assert key in str(error.value)


@pytest.mark.parametrize("changes, field", [
    ({"router": False}, "router"), ({"profiles": []}, "profiles"), ({"profiles": {"short": []}}, "profiles.short"),
])
def test_tables_are_checked(changes, field):
    with pytest.raises(ConfigError) as error:
        parse(dict(settings(), **changes))
    assert field + " is a table" in error.value.problems


def test_named_instances_resolve_to_ports_in_the_order_of_the_profile(tmp_path):
    path = tmp_path / "partner.toml"
    path.write_text("""
home = "partner"
model = "answer"
[router]
enabled = true
instance = "classifier"
model = "choose"
fallback = "short"
[profiles.short]
description = "Simple questions"
instances = ["gpu1", "gpu0"]
[profiles.long]
description = "Harder questions"
ollama_port = 11439
[instances.gpu0]
port = 11434
device = "gpu:0"
max_parallel = 32
[instances.gpu1]
port = 11435
device = "gpu:1"
[instances.classifier]
port = 11438
device = "cpu"
""", encoding="utf-8")
    config = load(str(path))
    assert config.instances == (Instance("gpu0", 11434, "gpu:0", 32), Instance("gpu1", 11435, "gpu:1", 1),
                                Instance("classifier", 11438, "cpu", 1))
    assert config.router.ollama_port == 11438
    assert config.profiles[0].ollama_ports == (11435, 11434)
    assert config.profiles[1].ollama_ports == (11439,)
    with pytest.raises(FrozenInstanceError):
        config.instances[0].port = 1234


@pytest.mark.parametrize("device", ["auto", "cpu", "gpu:9", "gpu:10", "gpu:63", "GPU-01234567-89ab-cdef-ABCD-0123456789ab"])
def test_named_instances_do_not_require_a_router(device):
    config = parse({"home": "partner", "model": "answer",
                    "instances": {"first": {"port": 1}, "gpu_1-a": {"port": 65535, "device": device}}})
    assert config.router is None and config.profiles == ()
    assert config.instances == (Instance("first", 1, "auto", 1), Instance("gpu_1-a", 65535, device, 1))


@pytest.mark.parametrize("table, field", [
    ([], "instances is a table"), ({"x": []}, "instances.x is a table"),
    ({"UPPER": {"port": 1}}, "name matching"), ({"x" * 33: {"port": 1}}, "name matching"),
    ({"x": {}}, "instances.x.port is needed"), ({"x": {"port": 0}}, "instances.x.port"),
    ({"x": {"port": True}}, "instances.x.port"), ({"x": {"port": 65536}}, "instances.x.port"),
    ({"x": {"port": 1}, "y": {"port": 1}}, "instances.y.port is already used by instances.x"),
    ({"x": {"port": 1, "max_parallel": False}}, "instances.x.max_parallel"),
    ({"x": {"port": 1, "max_parallel": 0}}, "instances.x.max_parallel"),
    ({"x": {"port": 1, "max_parallel": 33}}, "instances.x.max_parallel"),
    ({"x": {"port": 1, "devce": "cpu"}}, "instances.x.devce is not a setting"),
])
def test_bad_instance_settings_are_named(table, field):
    with pytest.raises(ConfigError) as error:
        parse({"home": "partner", "model": "answer", "instances": table})
    assert field in str(error.value)


def test_toml_refuses_a_duplicate_instance_name(tmp_path):
    path = tmp_path / "partner.toml"
    path.write_text('home = "partner"\nmodel = "answer"\n[instances.x]\nport = 1\n[instances.x]\nport = 2\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="not TOML"):
        load(str(path))


@pytest.mark.parametrize("device", [True, 0, "", "gpu", "gpu:-1", "gpu:64", "gpu:00", "gpu:0,1", "GPU-01234567",
                                     "GPU-01234567-89ab-cdef-abcd-0123456789ag", "GPU-01234567-89ab-cdef-abcd-0123456789abcd"])
def test_device_must_be_an_exact_selector(device):
    with pytest.raises(ConfigError, match="instances.x.device"):
        parse({"home": "partner", "model": "answer", "instances": {"x": {"port": 1, "device": device}}})


@pytest.mark.parametrize("ref", ["missing", [], {}, 2, True])
def test_unknown_or_malformed_instance_references_are_reported_together(ref):
    raw = settings()
    raw["router"]["instance"] = ref
    raw["profiles"]["long"]["instances"] = [ref]
    with pytest.raises(ConfigError) as error:
        parse(raw)
    assert "router.instance" in str(error.value) and "profiles.long.instances[0]" in str(error.value)


@pytest.mark.parametrize("refs", [[], "one", ["one", "one"]])
def test_profiles_take_a_nonempty_list_of_distinct_instances(refs):
    raw = settings()
    raw["instances"] = {"one": {"port": 11434}}
    raw["profiles"]["short"]["instances"] = refs
    with pytest.raises(ConfigError, match="profiles.short.instances"):
        parse(raw)


@pytest.mark.parametrize("ports", [{"ollama_port": 11434}, {"ollama_ports": [11435]}])
def test_instance_references_and_direct_ports_are_mutually_exclusive(ports):
    raw = settings()
    raw["instances"] = {"one": {"port": 11434}}
    raw["router"].update(instance="one", ollama_port=11436)
    raw["profiles"]["short"].update(instances=["one"], **ports)
    with pytest.raises(ConfigError) as error:
        parse(raw)
    assert "router takes either" in str(error.value) and "profiles.short takes either" in str(error.value)

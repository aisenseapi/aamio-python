"""Optional routing, admission, local GPU hints and isolation. No network or GPU required."""
import concurrent.futures
import json
from pathlib import Path
import sys
import threading
import time

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio_ollama import cli, instances, model, protocol, routing
from aamio_ollama.jobs import Jobs
from aamio_ollama.config import ConfigError, parse
from aamio_ollama.worker import Worker


def raw():
    return dict(home="test-home", model="small", model_parallel=8, system="local",
                instances={"a": dict(port=11434, device="gpu:0", max_parallel=4),
                           "b": dict(port=11437, device="gpu:1", max_parallel=4),
                           "c": dict(port=11438, device="cpu", max_parallel=4)},
                router=dict(enabled=True, model="choose", instance="c", fallback="fast", adaptive=True),
                profiles={"fast": dict(instances=["a", "b"], description="quick", think=False, num_predict=256),
                          "deep": dict(instances=["a", "b"], description="several steps", model="other", think=True,
                                       num_predict=1024, max_parallel=4, max_per_instance=2)})


@pytest.fixture
def gpu(monkeypatch):
    samples = {}
    monkeypatch.setattr(instances.Load, "current", lambda self: samples.copy())
    monkeypatch.setattr(model, "where", lambda *a, **kw: None)
    monkeypatch.setattr(routing, "decide", lambda a, b, text, *args: "deep" if text.startswith("deep") else "fast")
    return samples


def test_old_setup_and_disabled_never_call_classifier(monkeypatch):
    monkeypatch.setattr(routing, "decide", lambda *args: pytest.fail("Unexpected routing"))
    disabled = raw()
    disabled["router"]["enabled"] = False
    for cfg in (parse(dict(home="h", model="small")), parse(disabled)):
        worker = Worker(cfg, chat=lambda port, name, system, question, *args, **kw: question)
        assert worker.router is None and worker.config.model_tries == 2
        assert worker._ask_model("hello") == "hello"


def test_profile_changes_only_the_declared_fields(gpu):
    calls = []
    w = Worker(parse(raw()), chat=lambda *a, **kw: calls.append((a, kw)) or "done")
    assert w._ask_model("deep test") == "done"
    assert w._ask_model("fast test") == "done"
    assert w.config.model_tries == 1
    assert [(a[:4], a[5:], kw) for a, kw in calls] == [
        ((11434, "other", "local", "deep test"), (1024, 0.2, -1), {"think": True}),
        ((11437, "small", "local", "fast test"), (256, 0.2, -1), {"think": False})]
    assert w.router.snapshot()["active"] == {"fast": 0, "deep": 0}


def test_profiles_use_independent_settings_and_the_operator_byte_ceiling(gpu):
    cfg = raw()
    cfg.update(temperature=0.6, max_answer_bytes=90)
    cfg["profiles"]["deep"].update(system="Work in steps.", temperature=0, max_answer_bytes=300)
    cfg["profiles"]["fast"].update(max_answer_bytes=24)
    text = 'Æøå\n"🌊' * 100
    calls = []
    w = Worker(parse(cfg), chat=lambda *args, **kw: calls.append(args) or text)
    assert w._ask_model("deep") == protocol.fit(text, 90)[0]
    assert w._ask_model("fast") == protocol.fit(text, 24)[0]
    assert [(a[2], a[5], a[6]) for a in calls] == [("Work in steps.", 1024, 0), ("local", 256, 0.6)]
    assert w.router.snapshot()["counts"]["trimmed.fast"] == 1


@pytest.mark.parametrize("failure", [None, "partial", "incomplete", "timeout", "failed", "busy"])
def test_profile_limit_survives_queue_reopen_and_the_incomplete_marker(tmp_path, gpu, failure):
    cfg = raw()
    cfg.update(home=str(tmp_path), model_parallel=1)
    cfg["profiles"]["fast"].update(max_answer_bytes=23)
    text = 'æ"\n🌊' * 50

    def chat(*args, **kwargs):
        if failure == "partial":
            raise model.ModelError("incomplete", "length", False, partial=text)
        if failure == "failed":
            raise RuntimeError("failed")
        if failure:
            raise model.ModelError(failure, "No model reply", False)
        return text

    w = Worker(parse(cfg), chat=chat)
    if failure == "busy":
        w.router.reserve = lambda *args: None
    w.jobs = Jobs(w.config.jobs_path)
    try:
        ask = protocol.Ask("A" * 43, "a" * 32, "ab" * 32, "fast", protocol.question_sha("fast"), "lan")
        assert w.jobs.take(ask, 4, 1, 30)[0] == "new"
        assert w.answer_next()
    finally:
        w.jobs.close()
    queue = Jobs(w.config.jobs_path)
    try:
        row = queue.claim_answer()
        assert row["kind"] == ("error" if failure else "answer")
        assert row["code"] == {"partial": "incomplete", "busy": "unreachable"}.get(failure, failure)
        assert row["answer"].startswith("Avkortet: ") == (failure == "partial")
        assert row["answer"].endswith("…") and protocol.json_size(row["answer"]) <= 23
    finally:
        queue.close()


@pytest.mark.parametrize("enabled", [False, True])
def test_stop_during_generation_then_restart_without_routing(tmp_path, gpu, enabled):
    cfg = raw()
    cfg.update(home=str(tmp_path), model_parallel=1)
    cfg["router"]["enabled"] = enabled

    def stop(*args, **kwargs):
        raise KeyboardInterrupt

    worker = Worker(parse(cfg), chat=stop)
    worker.jobs = Jobs(worker.config.jobs_path)
    try:
        ask = protocol.Ask("A" * 43, "a" * 32, "ab" * 32, "fast", protocol.question_sha("fast"), "lan")
        worker.jobs.take(ask, 4, 1, 30)
        with pytest.raises(KeyboardInterrupt):
            worker.answer_next()
    finally:
        worker.jobs.close()

    cfg["router"]["enabled"] = False
    recovered = Worker(parse(cfg))
    queue = Jobs(recovered.config.jobs_path)
    try:
        assert recovered.config.model_tries == 2
        result = queue.resume(recovered.config.model_tries)
        if enabled:
            assert result["given_up"] == 1 and queue.claim_question() is None
            assert queue.claim_answer()["code"] == "interrupted"
        else:
            assert result["asked_again"] == 1 and queue.claim_question()["model_tries"] == 2
            assert queue.claim_answer() is None
    finally:
        queue.close()


def test_partner_service_and_smaller_transport_still_bound_the_answer():
    from aamio.crypto import Keys
    from aamio.runtime import MESSAGE_MAX_BYTES

    w = Worker(parse(dict(home="home", model="gemma", max_answer_bytes=65000)))
    data = protocol.reply_data("a" * 32)
    answer = '🐟\n"' * 14000
    text, cut = protocol.fit(answer, w._room(data, None))
    assert cut and protocol.json_size(text) > 45000
    body = dict(text=text, data=data, reply_to="a" * 20, seen="0" * 64, re="0" * 64)
    body["from"] = "0" * 8
    payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    assert len(Keys.generate().seal(Keys.generate().public, payload).encode()) <= MESSAGE_MAX_BYTES
    assert 16 <= w._room(data, 400) < 160
    assert w._room(data, 64) < 16


@pytest.mark.parametrize("actual, expected", [(2658, 2658), (65000, 3200)])
def test_live_transport_can_only_reduce_the_configured_limit(actual, expected, monkeypatch):
    from types import SimpleNamespace
    from aamio.crypto import Keys, unb64url
    from aamio.errors import CodedRuntimeError

    w = Worker(parse(dict(home="home", model="gemma")))
    key = Keys.generate().public
    calls = []
    service = SimpleNamespace()
    w.rt = SimpleNamespace(transport_service=lambda: service)
    monkeypatch.setattr(w, "route", lambda peer: (None, 3200))
    assert w._delivery_route(key) == (None, 3200)  # older core

    def limits(pk, wait):
        calls.append((pk, wait))
        return {"sealed": True, "max_content": actual}

    service.limits = limits
    assert w._delivery_route(key) == (None, expected)
    assert calls == [(unb64url(key), w.config.send_wait)]
    service.limits = lambda *a, **kw: {"sealed": False}
    assert w._delivery_route(key) == ("not_sealed", None)

    def not_up(*a, **kw):
        raise CodedRuntimeError("transport_down", "lan did not come up within 30 seconds")

    service.limits = not_up
    assert w._delivery_route(key) == ("transport_down", None)  # kept and tried again by deliver_next
    service.limits = lambda *a, **kw: {}
    assert w._delivery_route(key) == ("transport_limits: KeyError", None)
    monkeypatch.setattr(w, "route", lambda peer: (None, None))
    assert w._delivery_route(key) == (None, None)  # HTTPS


@pytest.mark.parametrize("hot", [(95, 3000, 62), (35, 600, 50), (35, 2000, 85)])
def test_load_changes_and_missing_telemetry(gpu, hot):
    cool = (15, 4000, 52)
    w = Worker(parse(raw()), chat=lambda port, *a, **kw: port)
    gpu.update({"gpu:0": hot, "gpu:1": cool})
    assert [w._ask_model("fast") for _ in range(2)] == [11437, 11437]
    gpu.update({"gpu:0": cool, "gpu:1": hot})
    assert [w._ask_model("fast") for _ in range(2)] == [11434, 11434]
    del gpu["gpu:1"]
    assert set(w._ask_model("fast") for _ in range(2)) == {11434, 11437}


def test_burst_cannot_oversubscribe_a_card_or_a_profile(gpu):
    gpu.update({"gpu:0": (97, 2800, 67), "gpu:1": (8, 4100, 44)})
    blocked = threading.Barrier(8, timeout=5)
    def chat(port, name, *a, **kw):
        blocked.wait()
        return port, name
    w = Worker(parse(raw()), chat=chat)
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        results = list(pool.map(w._ask_model, ["deep"] * 8))
    for port in (11434, 11437):
        assert results.count((port, "other")) == 2
        assert results.count((port, "small")) == 2
    assert w.router.snapshot()["counts"]["fallback.deep"] == 4


def test_no_ambiguous_chat_resent_even_on_retryable_failure(gpu):
    sent = []
    def chat(port, *a, **kw):
        sent.append(port)
        raise model.ModelError("unreachable", "connection lost after send", True)
    w = Worker(parse(raw()), chat=chat)
    with pytest.raises(model.ModelError):
        w._ask_model("deep")
    assert sent == [11434]
    assert w.router.snapshot()["active"]["deep"] == 0


def test_failed_model_preflight_can_use_safe_fallback(gpu, monkeypatch):
    def where(port, name, **kw):
        if name == "other":
            raise model.ModelError("cloud", "off device", False)
    monkeypatch.setattr(model, "where", where)
    w = Worker(parse(raw()), chat=lambda port, name, *a, **kw: name)
    assert w._ask_model("deep") == "small"
    assert w.router.snapshot()["counts"]["unavailable.deep"] == 2


def test_fallback_uses_its_own_defaults_without_changing_other_profiles(gpu, monkeypatch):
    settings = raw()
    settings["profiles"]["fast"].update(system="brief", temperature=0.0, max_answer_bytes=20)
    monkeypatch.setattr(cli, "load", lambda path: parse(settings))
    cfg, error = cli._config("unused")
    assert not error
    calls = []
    w = Worker(cfg, chat=lambda *args, **kw: calls.append(args) or "x" * 50)
    assert w._ask_model("deep") == "x" * 50
    def timeout(*args):
        raise model.ModelError("timeout", "No choice", False)

    monkeypatch.setattr(routing, "decide", timeout)
    assert w._ask_model("deep") == "x" * 17 + "…"
    assert [(a[2], a[6]) for a in calls] == [("local", 0.2), ("brief", 0.0)]


def test_a_busy_card_can_release_a_slot_without_downgrading(gpu):
    w = Worker(parse(raw()), chat=lambda port, name, *a, **kw: (port, name))
    router = w.router
    router.ports[11434] = 4
    router.by_profile["deep",11437] = 2
    router.active["deep"] = 2
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        task = pool.submit(w._ask_model, "deep")
        time.sleep(.06)
        assert not task.done()
        with router.lock:
            router.ports[11434] -= 1
            router.lock.notify_all()
        assert task.result(2) == (11434, "other")


def test_listener_disappears_before_classification_or_chat(monkeypatch):
    def guard(port):
        if port == 11438:
            raise RuntimeError("router busy")
        if port == 11434:
            raise OSError("runner gone")
        return True
    monkeypatch.setattr(instances.Load, "current", lambda self: {})
    monkeypatch.setattr(model, "where", lambda *a, **kw: None)
    w = Worker(parse(raw()), model_guard=guard, chat=lambda port, *a, **kw: port)
    assert w._ask_model("hi") == 11437
    assert w.router.snapshot()["counts"]["router.unreachable"] == 1


def test_cli_probes_the_configured_fallback(monkeypatch):
    settings = raw()
    settings["profiles"]["fast"].update(instances=["b"], model="fallback-answer")
    monkeypatch.setattr(cli, "load", lambda path: parse(settings))
    cfg, error = cli._config("dummy")
    assert not error and (cfg.ollama_port, cfg.model, cfg.think, cfg.num_predict) == (11437,"fallback-answer",False,256)


def test_doctor_probes_the_fallback_with_its_actual_instructions(tmp_path, gpu, monkeypatch):
    settings = raw()
    settings["home"] = str(tmp_path)
    settings["profiles"]["fast"].update(system="brief", temperature=0.0)
    monkeypatch.setattr(cli, "load", lambda path: parse(settings))
    monkeypatch.setattr(model, "installed", lambda port: ["small"])
    monkeypatch.setattr(cli, "decide", lambda *args: "deep")
    calls = []
    monkeypatch.setattr(model, "chat", lambda *a, **kw: calls.append(a) or "ok")
    cli.doctor("dummy", True)
    assert [(args[2], args[6]) for args in calls] == [("brief", 0.0)]


def test_one_locality_check_per_endpoint_and_refuse_late_answer(monkeypatch):
    elapsed = [0.0]
    calls = []
    monkeypatch.setattr(routing.time, "monotonic", lambda: elapsed[0])
    def http(port, method, path, payload, timeout):
        calls.append((path, timeout))
        elapsed[0] += .28
        if path == "/api/show":
            row = {"details":{"format":"gguf"}, "thinking":{"values":[True,False]}}
        elif path == "/v1/systemone":
            row = {"model":"choose","answers":{"route":{"type":"choice","choice":"deep"}}}
        else:
            row = {"done":True, "message":{"role":"assistant","content":"late"}}
        return 200, json.dumps(row).encode()
    monkeypatch.setattr(model, "_call", http)
    settings = raw()
    settings["router"]["adaptive"] = False
    w = Worker(parse(dict(settings, model_timeout=1)))
    with pytest.raises(model.ModelError, match="deadline"):
        w._ask_model("hi")
    assert [x[0] for x in calls] == ["/api/show", "/v1/systemone", "/api/show", "/api/chat"]
    assert calls[-1][1] == pytest.approx(.16)


def test_isolated_instance_settings(monkeypatch):
    env = {"PATH":"example", "OLLAMA_HOST":"remote", "CUDA_VISIBLE_DEVICES":"all"}
    cfg = parse(raw())
    monkeypatch.setattr(instances, "devices", lambda: {"gpu:0":"GPU-test"})
    gpu = instances.environment(cfg.instances[0], env)
    cpu = instances.environment(cfg.instances[2], env)
    assert gpu["CUDA_VISIBLE_DEVICES"] == "GPU-test"
    assert gpu["OLLAMA_HOST"] == "127.0.0.1:11434"
    assert cpu["CUDA_VISIBLE_DEVICES"] == "-1" and cpu["OLLAMA_NO_CLOUD"] == "1"
    assert cpu["OLLAMA_NUM_PARALLEL"] == "4"
    assert env == {"PATH":"example", "OLLAMA_HOST":"remote", "CUDA_VISIBLE_DEVICES":"all"}
    with pytest.raises(ValueError):
        instances.environment(cfg.instances[1], env)


@pytest.mark.parametrize("field,value", [("adaptive", "yes"),("max_per_instance",True),("max_per_instance",0)])
def test_configuration_rejects_mistyped_hints(field, value):
    cfg = raw()
    (cfg["router"] if field == "adaptive" else cfg["profiles"]["deep"])[field] = value
    with pytest.raises(ConfigError):
        parse(cfg)


def test_cli_starts_only_named_instance(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text('home="home"\nmodel="small"\n[instances.local]\ndevice="cpu"\nport=11438\n')
    calls = []
    monkeypatch.setattr(instances.shutil, "which", lambda _: "ollama")
    monkeypatch.setattr(instances.subprocess, "call", lambda args, env: calls.append((args,env)) or 0)
    assert cli.main(["serve-instance","unknown","--config",str(path)]) == 2
    assert not calls
    assert cli.main(["serve-instance","local","--config",str(path)]) == 0
    args, env = calls[0]
    assert args == ["ollama","serve"] and env["OLLAMA_HOST"] == "127.0.0.1:11438"

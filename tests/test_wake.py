"""Reservation, reconnect and process-death boundaries for automatic wake."""

import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from aamio.wake import WakeQueue, WakeService, configuration, read_status
from test_pokes import post, listening, sse
from test_scopes import build


def poke(pid="one", live=600):
    return {"id": pid, "from": "stranger", "hash_prefix": "12345678", "places": ["open"], "expire_at": int(time.time()) + live}


def enqueue(queue, pid="one", target="ollama", live=600):
    queue.prepare(target, [poke(pid, live)])
    queue.saved(target, [pid])


def test_prepared_work_is_not_claimed_until_poke_is_saved(tmp_path):
    queue = WakeQueue(tmp_path / "jobs.db")
    queue.prepare("ollama", [poke()])
    assert queue.claim("ollama") is None
    queue.saved("ollama", ["one"])
    assert queue.claim("ollama").post_ids == ("one",)


def test_repeated_stream_and_restart_return_same_saved_answer(tmp_path):
    path = tmp_path / "jobs.db"
    queue = WakeQueue(path)
    enqueue(queue)
    first = queue.claim("ollama")
    queue.finish(first.wake_id, "completed", {"output": "The original answer"})
    queue = WakeQueue(path)
    queue.recover()
    enqueue(queue)
    assert queue.claim("ollama") is None
    assert len(queue.rows()) == 1
    assert queue.rows()[0]["result"]["output"] == "The original answer"


def test_independent_connections_cannot_reserve_two_rounds(tmp_path):
    path = tmp_path / "jobs.db"
    queue = WakeQueue(path)
    enqueue(queue, "one")
    enqueue(queue, "two")
    others = [WakeQueue(path) for _ in range(8)]
    with ThreadPoolExecutor(8) as pool:
        claimed = list(pool.map(lambda q: q.claim("ollama"), others))
    assert sum(one is not None for one in claimed) == 1


def test_uncertain_outlives_poke_and_blocks_other_targets(tmp_path):
    queue = WakeQueue(tmp_path / "jobs.db")
    enqueue(queue)
    first = queue.claim("ollama")
    queue.recover()
    with queue._db() as db:
        db.execute("UPDATE rounds SET expires=0 WHERE wake_id=?", (first.wake_id,))
    enqueue(queue, "new", "claude")
    assert queue.claim("claude") is None
    assert next(r for r in queue.rows() if r["wake_id"] == first.wake_id)["state"] == "uncertain"
    queue.resolve(first.wake_id, "failed")
    assert queue.claim("claude").post_ids == ("new",)
    assert queue.claim("ollama") is None


def test_pending_expiry_does_not_invoke_model(tmp_path):
    queue = WakeQueue(tmp_path / "jobs.db")
    enqueue(queue)
    with queue._db() as db:
        db.execute("UPDATE rounds SET expires=0")
    assert queue.claim("ollama") is None
    assert queue.rows()[0]["state"] == "expired"


@pytest.mark.parametrize("after_claim", [False, True])
def test_real_process_death_then_recovery(tmp_path, after_claim):
    path = tmp_path / "jobs.db"
    queue = WakeQueue(path)
    enqueue(queue)
    script = "from aamio.wake import WakeQueue; import os,sys; q=WakeQueue(sys.argv[1]); "
    if after_claim:
        script += "q.claim('ollama'); "
    script += "os._exit(17)"
    env = dict(os.environ, PYTHONPATH=os.path.abspath("src"))
    completed = subprocess.run([sys.executable, "-B", "-c", script, str(path)], env=env, timeout=15)
    assert completed.returncode == 17
    queue = WakeQueue(path)
    queue.recover()
    request = queue.claim("ollama")
    assert (request is None) == after_claim
    if after_claim:
        assert queue.rows()[0]["state"] == "uncertain"


class Adapter:
    def __init__(self):
        self.requests = []

    def perform(self, request):
        self.requests.append(request)
        return {"output": "Done"}


def service_for(tmp_path, adapter=None):
    runtime = build(str(tmp_path))
    service = WakeService(runtime, {"target": "ollama"}, adapter or Adapter())
    runtime.__dict__["_wake_service"] = service
    return runtime, service


def test_sse_duplicate_after_reconnect_starts_one_round_without_presence(tmp_path):
    runtime, service = service_for(tmp_path)
    stream = sse(("post", {"places": [0], "post": post("p1")}, 1))
    asked, waits = listening(runtime, [(200, stream, {}), (200, stream, {})])
    assert service.step() is True
    assert service.step() is False
    assert len(service.adapter.requests) == 1
    context = service.adapter.requests[0].context["pokes"][0]
    assert "text" not in context and "title" not in context and "key" not in context
    assert set(method for method, *_ in asked) == {"stream"}
    assert service.queue.rows()[0]["state"] == "completed"


def test_failed_queue_write_cannot_advance_board_cursor(tmp_path, monkeypatch):
    runtime, service = service_for(tmp_path)
    before = runtime.pokes._state()["cursor"]
    def fail(*args):
        raise OSError("disk full")
    monkeypatch.setattr(service.queue, "prepare", fail)
    with pytest.raises(OSError):
        runtime.pokes._keep(post("p1"), [0], [{"place": "open", "door": False}], 15, None)
    assert runtime.pokes._state()["cursor"] == before


def test_crash_between_queue_and_poke_file_is_reconciled_on_replay(tmp_path, monkeypatch):
    runtime, service = service_for(tmp_path)
    save = runtime._save_json
    def fail(*args, **kwargs):
        raise OSError("simulated interruption before poke file rename")
    monkeypatch.setattr(runtime, "_save_json", fail)
    where = [{"place": "open", "door": False}]
    with pytest.raises(OSError):
        runtime.pokes._keep(post("p1"), [0], where, 15, None)
    assert service.queue.claim("ollama") is None
    monkeypatch.setattr(runtime, "_save_json", save)
    runtime.pokes._keep(post("p1"), [0], where, 15, None)
    assert service.step()
    assert len(service.queue.rows()) == 1


def test_restart_after_poke_file_saved_before_queue_activation(tmp_path, monkeypatch):
    runtime, service = service_for(tmp_path)
    def fail(*args):
        raise OSError("simulated interruption before activation")
    monkeypatch.setattr(service.queue, "saved", fail)
    with pytest.raises(OSError):
        runtime.pokes._keep(post("p1"), [0], [{"place": "open", "door": False}], 15, None)
    runtime.__dict__.pop("_wake_service")
    adapter = Adapter()
    restarted = WakeService(runtime, {"target": "ollama"}, adapter).start()
    deadline = time.monotonic() + 3
    while not adapter.requests and time.monotonic() < deadline:
        time.sleep(0.01)
    restarted.close()
    assert len(adapter.requests) == 1
    assert restarted.queue.rows()[0]["state"] == "completed"


def test_model_timeout_is_uncertain_and_no_automatic_retry(tmp_path):
    class Timeout:
        def perform(self, request):
            raise TimeoutError("possibly accepted")
    _, service = service_for(tmp_path, Timeout())
    enqueue(service.queue)
    enqueue(service.queue, "two")
    assert service.step()
    assert not service.step()
    assert "uncertain" in [r["state"] for r in service.queue.rows()]


def test_shutdown_waits_for_owned_worker_before_detaching(tmp_path):
    entered, finish = threading.Event(), threading.Event()
    class Blocking:
        def perform(self, request):
            entered.set()
            assert finish.wait(3)
            return {"output": "done"}
    runtime, service = service_for(tmp_path, Blocking())
    enqueue(service.queue)
    service.start()
    assert entered.wait(2)
    closing = threading.Thread(target=service.close)
    closing.start()
    assert closing.is_alive()
    assert runtime.__dict__.get("_wake_service") is service
    finish.set()
    closing.join(3)
    assert not closing.is_alive()
    assert "_wake_service" not in runtime.__dict__


def test_disabled_default_does_not_create_database(tmp_path):
    runtime = build(str(tmp_path))
    assert configuration(runtime) is None
    assert not (tmp_path / "wake.sqlite3").exists()


def test_status_reads_an_active_home_without_runtime_or_writes(tmp_path, monkeypatch, capsys):
    from aamio import cli
    queue = WakeQueue(tmp_path / "wake.sqlite3")
    enqueue(queue)
    request = queue.claim("ollama")
    before = (tmp_path / "wake.sqlite3").stat().st_mtime_ns
    def forbidden(*args, **kwargs):
        raise AssertionError("status must not open the owned runtime")
    monkeypatch.setattr(cli, "Runtime", forbidden)
    assert cli.main(["--home", str(tmp_path), "poke", "wake", "status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["rounds"][0]["wake_id"] == request.wake_id
    assert status["rounds"][0]["state"] == "dispatching"
    assert (tmp_path / "wake.sqlite3").stat().st_mtime_ns == before


def test_status_of_missing_home_creates_nothing(tmp_path):
    path = tmp_path / "absent"
    assert read_status(path) == []
    assert not path.exists()


def test_uncertain_claude_retains_session_for_reconciliation(tmp_path):
    from aamio.wake_claude import ClaudeWakeError
    class MissingReceipt:
        def perform(self, request):
            raise ClaudeWakeError("unknown", uncertain=True, session_id="session-test")
    _, service = service_for(tmp_path, MissingReceipt())
    enqueue(service.queue)
    assert service.step()
    assert service.queue.rows()[0]["result"]["session_id"] == "session-test"


def test_configuration_is_explicit_and_bounds_time(tmp_path):
    from aamio import cli
    from aamio.wake_cli import run
    from types import SimpleNamespace
    runtime = build(str(tmp_path))
    args = SimpleNamespace(wake_command="configure", target="ollama", model="qwen3:4b", port=11434,
                           timeout=120, budget_usd=0.25)
    run(args, runtime, lambda value: None)
    assert configuration(runtime)["enabled"] is True
    args.timeout = 301
    with pytest.raises(ValueError):
        run(args, runtime, lambda value: None)


def test_expired_authorization_never_reserves_or_calls_a_worker(tmp_path):
    _, service = service_for(tmp_path)
    service.config["expires_at"] = time.time() - 1
    enqueue(service.queue)
    assert not service.step()
    assert service.queue.rows()[0]["state"] == "pending"
    assert service.adapter.requests == []


def test_two_identity_namespaces_have_distinct_host_session_ids(tmp_path):
    first = WakeQueue(tmp_path / "a.db", namespace="key-a")
    second = WakeQueue(tmp_path / "b.db", namespace="key-b")
    enqueue(first)
    enqueue(second)
    assert first.claim("ollama").wake_id != second.claim("ollama").wake_id


def test_invalid_optional_wake_does_not_stop_plain_poke_listener(tmp_path):
    from types import SimpleNamespace
    runtime = build(str(tmp_path))
    runtime._save_json("wake.json", {"enabled": True, "target": "not-a-host"})
    runtime.stop = threading.Event()
    notes = []
    runtime._note_trouble = lambda *args: notes.append(args)
    token = object()
    runtime.__dict__["_pokes"] = SimpleNamespace(listening=lambda: True, start=lambda stop: token)
    runtime._start_pokes()
    assert runtime.poke_listener is token
    assert notes == [("wake", "stopped", "automatic waking could not start: ValueError")]


def test_a_finished_turn_that_sent_nothing_lets_the_next_poke_have_its_round(tmp_path):
    # A model answered a door's poke with nothing, and the uncertain round held back every poke after it until its owner
    # ended it (the release check of 7 December 2026). Such a round fails now, says what the model did, and the next
    # poke has its round.
    from aamio.wake_ollama import OllamaWakeError

    class Empty:
        def __init__(self):
            self.requests = []

        def perform(self, request):
            self.requests.append(request)
            if len(self.requests) == 1:
                error = OllamaWakeError("empty", "the model returned no answer")
                error.tool_calls = [{"name": "poke_show", "post_id": request.post_ids[0]}]
                raise error
            return {"output": "Done"}

    adapter = Empty()
    runtime, service = service_for(tmp_path, adapter)
    lines = []
    runtime.log = lines.append
    enqueue(service.queue, "one")
    enqueue(service.queue, "two")
    assert service.step() and service.step()
    rows = {row["wake_id"]: row for row in service.queue.rows()}
    first, second = (rows[request.wake_id] for request in adapter.requests)
    assert first["state"] == "failed" and first["result"]["code"] == "empty"
    assert first["result"]["tool_calls"] == [{"name": "poke_show", "post_id": adapter.requests[0].post_ids[0]}]
    assert second["state"] == "completed"
    assert not [line for line in lines if "holds back" in line]


def test_a_round_that_fails_says_why_in_its_status_and_its_log(tmp_path):
    # The owner saw "uncertain (OllamaWakeError)" and nothing about the model running out of room, nor how to go on (a
    # field test of 7 December 2026).
    from aamio.wake_cli import status
    from aamio.wake_ollama import OllamaWakeError

    class OutOfRoom:
        def perform(self, request):
            error = OllamaWakeError("incomplete", "the model used its whole output limit of 1024 tokens before it finished")
            error.uncertain = True
            raise error

    class NoTools:
        def perform(self, request):
            raise OllamaWakeError("no_tools", "this model cannot read pokes through tools; select a tool-capable model")

    (tmp_path / "uncertain").mkdir()
    runtime, service = service_for(tmp_path / "uncertain", OutOfRoom())
    lines = []
    runtime.log = lines.append
    enqueue(service.queue)
    assert service.step()
    row = service.queue.rows()[0]
    assert row["state"] == "uncertain"
    assert row["result"] == {"code": "incomplete", "message": "the model used its whole output limit of 1024 tokens before it finished"}
    wake_id = row["wake_id"]
    assert "wake %s: uncertain (incomplete): the model used its whole output limit of 1024 tokens before it finished" % wake_id in lines
    assert ("wake %s holds back new rounds until you end it, after checking that its worker has stopped: "
            "aamio poke wake resolve %s --outcome failed --worker-stopped" % (wake_id, wake_id)) in lines
    told = status(str(tmp_path / "uncertain"))
    assert told["rounds"][0]["result"]["message"].startswith("the model used its whole output limit")
    assert "aamio poke wake resolve WAKE_ID" in told["note"]

    (tmp_path / "failed").mkdir()
    runtime, service = service_for(tmp_path / "failed", NoTools())
    lines = []
    runtime.log = lines.append
    enqueue(service.queue)
    assert service.step()
    row = service.queue.rows()[0]
    assert row["state"] == "failed" and row["result"]["message"].startswith("this model cannot read pokes through tools")
    assert not [line for line in lines if "holds back" in line], "a failed round holds nothing back"


# A check of 15 December 2026: once the authorization had run out, the worker stopped and `poke wake run` went on
# listening, taking pokes into a queue nobody served while the local status said all was well. The command now ends
# with its worker, and says why.

def _run_with(tmp_path, monkeypatch, service, listen):
    from types import SimpleNamespace
    from aamio import wake_cli
    runtime = build(str(tmp_path))
    monkeypatch.setattr(wake_cli, "start_configured", lambda rt: service)
    runtime.__dict__["_pokes"] = SimpleNamespace(run=listen)
    return wake_cli.run(SimpleNamespace(wake_command="run"), runtime, lambda value: None)


def _fake_service():
    from types import SimpleNamespace
    service = SimpleNamespace(stop=threading.Event(), target="ollama", ended=None, closed=False)
    service.close = lambda: (service.stop.set(), setattr(service, "closed", True))
    return service


@pytest.mark.parametrize("why,code,said", [("expired", 0, "expired"), ("error", 1, "error")])
def test_wake_run_ends_when_its_worker_ends_by_itself(tmp_path, monkeypatch, capsys, why, code, said):
    service = _fake_service()
    heard = []
    threading.Timer(0.2, lambda: (setattr(service, "ended", why), service.stop.set())).start()
    started = time.monotonic()
    assert _run_with(tmp_path, monkeypatch, service, lambda stop: heard.append(stop.wait(10))) == code
    assert time.monotonic() - started < 5 and heard == [True] and service.closed
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert lines[0]["listening"] is True
    assert lines[-1]["listening"] is False and said in lines[-1]["reason"]


def test_wake_run_ended_by_the_user_says_nothing_of_the_worker(tmp_path, monkeypatch, capsys):
    service = _fake_service()

    def interrupted(stop):
        raise KeyboardInterrupt

    assert _run_with(tmp_path, monkeypatch, service, interrupted) == 0
    out = capsys.readouterr().out
    assert service.closed and "expired" not in out and "error" not in out


def test_a_real_worker_whose_authorization_runs_out_ends_wake_run(tmp_path, monkeypatch, capsys):
    from aamio import wake_cli
    runtime, service = service_for(tmp_path)
    service.config["expires_at"] = time.time() + 0.5
    monkeypatch.setattr(wake_cli, "start_configured", lambda rt: service.start())
    heard = []
    monkeypatch.setattr(runtime.pokes, "run", lambda stop: heard.append(stop.wait(15)))
    from types import SimpleNamespace
    started = time.monotonic()
    assert wake_cli.run(SimpleNamespace(wake_command="run"), runtime, lambda value: None) == 0
    assert time.monotonic() - started < 10 and heard == [True] and service.ended == "expired"
    assert "expired" in capsys.readouterr().out.splitlines()[-1]


def test_a_worker_that_fails_marks_itself_ended(tmp_path):
    _, service = service_for(tmp_path)

    def broken():
        raise RuntimeError("model gone")

    service.step = broken
    service.run()
    assert service.stop.is_set() and service.ended == "error"

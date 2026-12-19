"""aamio-ollama end to end (programs/ollama): an asking home and the model partner over the lan transport on 127.0.0.1.

The lan transport from addons/lan runs on 127.0.0.1, each home on a UDP port of its own with the other named as its
peer and broadcast off, and the aamio service is at http://127.0.0.1:9, where nobody answers. Ollama is a stand-in on
127.0.0.1 that answers "Svar:" and the question. Nothing leaves the machine.

A question over a sealed route gets the model's answer once; the same question again gets the same answer without the
model; a key that may not ask, and a message marked as sent by a program, get nothing. A stop between the model and the
send leaves the answer to go at the next start. After a receipt of kind 3 the answer goes again at once in a new
session; after a receipt of kind 4 it waits until the question is asked again (contract 3, A7.1).
"""

import json
import os
import pathlib
import socket
import sqlite3
import sys
import threading
import time

import pytest

from loopback_ports import free_udp_ports as free_ports

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
LAN = ROOT / "addons" / "lan" / "src"
OLLAMA = ROOT / "programs" / "ollama" / "src"
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(LAN))
sys.path.insert(0, str(OLLAMA))

from aamio import addons, transports
from aamio.crypto import Keys
from aamio.runtime import Runtime
from aamio_ollama import client, protocol
from aamio_ollama import worker as worker_module
from aamio_ollama.cli import doctor, main
from aamio_ollama.config import parse
from aamio_ollama.worker import Worker, ended_of
from ollama_fake import FakeOllama

NOWHERE = "http://127.0.0.1:9"


def lan_variables(port, peer):
    return {"AAMIO_LAN_PORT": str(port), "AAMIO_LAN_BIND": "127.0.0.1", "AAMIO_LAN_BROADCAST": "none", "AAMIO_LAN_PEERS": "127.0.0.1:%d" % peer}


def until(condition, seconds=30, what="it never happened"):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, what
        time.sleep(0.1)


@pytest.fixture
def lan_env(tmp_path, monkeypatch):
    """lan named in AAMIO_ADDONS, the transports' folders under tmp_path, and the packages on the path a child process gets."""
    monkeypatch.syspath_prepend(str(LAN))
    monkeypatch.setenv("AAMIO_ADDONS", "aamio_lan")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(SRC), str(LAN)]))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    for key in ("AAMIO_LAN_PORT", "AAMIO_LAN_BIND", "AAMIO_LAN_BROADCAST", "AAMIO_LAN_PEERS", "AAMIO_HOST"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(addons, "_home", None)
    monkeypatch.setattr(addons, "_cache", {})
    return tmp_path


@pytest.fixture
def fake():
    server = FakeOllama(answer=lambda payload: "Svar:\n" + payload["messages"][-1]["content"])
    yield server
    server.close()


class Pair:
    """The asking home a, with a listener as aamio serve runs it, and the model partner's home b with its worker."""

    def __init__(self, root, fake, settings):
        self.root = root
        self.port_a, self.port_b = free_ports(2)
        a = Runtime(home=str(root / "a"), host=NOWHERE, archive=False)
        b = Runtime(home=str(root / "b"), host=NOWHERE, archive=False)
        a.partner_add("model", b.keys.public)
        b.partner_add("asker", a.keys.public)
        transports.bind(a, "model", "lan")
        transports.bind(b, "asker", "lan")
        self.a_key, self.b_key = a.keys.public, b.keys.public
        # The worker opens the home itself.
        b.close()
        self.a = None
        self._open_asker(a)
        values = {"home": str(root / "b"), "model": "test:1b", "allowed_keys": [self.a_key], "host": NOWHERE,
                  "ollama_port": fake.port, "send_wait": 5, "resend_gap": 0, "model_timeout": 10}
        values.update(settings)
        self.config = parse(values)
        self.lines = []
        self.worker = None
        self.stop = None
        self.thread = None

    def _open_asker(self, runtime=None):
        self.a = runtime or Runtime(home=str(self.root / "a"), host=NOWHERE, archive=False)
        self.a.transport_service().environ = dict(os.environ, **lan_variables(self.port_a, self.port_b))
        self.a.work_budget = 5
        self.a.start(require_inbox=False)
        self.wait_for_lan(self.a, "asker")

    @staticmethod
    def wait_for_lan(runtime, side):
        # start() launches the child. Only ready, after bind, means it can receive the first UDP frame.
        service = runtime.transport_service()
        until(lambda: service.status().get("lan") == "up", seconds=10, what=side + " LAN did not become ready")

    def runtime(self):
        rt = Runtime(home=self.config.home, host=NOWHERE, archive=False)
        rt.transport_service().environ = dict(os.environ, **lan_variables(self.port_b, self.port_a))
        return rt

    def open_worker(self):
        self.worker = Worker(self.config, runtime_factory=self.runtime, log=self.lines.append).open()
        self.wait_for_lan(self.worker.rt, "worker")
        return self.worker

    def start(self):
        self.open_worker()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.worker.run, args=(self.stop,), daemon=True)
        self.thread.start()

    def halt(self):
        if self.thread is not None:
            self.stop.set()
            self.thread.join(60)
            assert not self.thread.is_alive(), "the worker did not stop"
            self.thread = None
        if self.worker is not None:
            self.worker.close()
            self.worker = None

    def restart_asker(self, forget=False):
        """a starts again; with forget, without the transport state it kept, as a device that keeps its sessions in memory."""
        kept = pathlib.Path(self.a.transport_service().carry().path)
        self.a.close()
        if forget:
            kept.unlink()
        self._open_asker()

    def send_ask(self, text, request_id=None):
        request_id = request_id or protocol.new_id()
        sent = self.a.send("model", text, data=protocol.ask_data(request_id))
        assert sent["status"] == "confirmed", sent
        return request_id

    def reply(self, request_id, seconds=20):
        """The answer to request_id as a reads it, or None after seconds."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            for entry in self.a.read(wait=1):
                reply = protocol.parse_reply(entry, self.b_key, request_id)
                if reply is not None:
                    return reply
        return None

    def ask(self, question, **options):
        return client.ask(self.a, "model", question, **dict({"wait": 40, "every": 15}, **options))

    def job(self, request_id):
        with sqlite3.connect(self.config.jobs_path, timeout=10) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM jobs WHERE request_id=?", (request_id,)).fetchone()
        return dict(row) if row is not None else {}

    def receive_only(self, request_id, seconds=30):
        """Stop before inference. A full step after an empty read could already answer the question."""
        deadline = time.monotonic() + seconds
        while self.job(request_id).get("state") != "received":
            assert time.monotonic() < deadline, self.lines
            self.worker.intake(1)

    def serve_until(self, condition, seconds=30):
        deadline = time.monotonic() + seconds
        while not condition():
            assert time.monotonic() < deadline, self.lines
            self.worker.step(wait=1)

    def close(self):
        try:
            self.halt()
        finally:
            self.a.close()


@pytest.fixture
def pair(lan_env, fake):
    made = []

    def make(**settings):
        made.append(Pair(lan_env, fake, settings))
        return made[-1]

    yield make
    for each in made:
        each.close()


def test_a_question_over_a_sealed_route_gets_the_models_answer_once(pair, fake):
    p = pair()
    p.start()
    reply = p.ask("Hva er 2 + 2?\nSvar kort.")
    assert reply is not None, p.lines
    assert reply["kind"] == "answer" and reply["text"] == "Svar:\nHva er 2 + 2?\nSvar kort." and reply["via"] == "lan"
    assert reply["re"] in reply["asked_as"], "re names the ask it answers"
    assert fake.questions() == ["Hva er 2 + 2?\nSvar kort."], "only the question's text reached the model"
    assert fake.calls[0]["model"] == "test:1b" and fake.calls[0]["messages"][0] == {"role": "system", "content": p.config.system}
    until(lambda: p.job(reply["id"]).get("state") == "delivered", what=p.lines)
    job = p.job(reply["id"])
    assert job["question"] is None and job["transport_outcome"] == "confirmed" and job["answer"] == reply["text"]


def test_the_same_question_again_gets_the_answer_made_already_and_the_model_is_not_asked(pair, fake):
    p = pair()
    p.start()
    first = p.ask("Hva er hovedstaden i Norge?")
    again = p.ask("Hva er hovedstaden i Norge?", request_id=first["id"])
    assert again is not None and again["text"] == first["text"], p.lines
    assert len(fake.calls) == 1
    until(lambda: p.job(first["id"]).get("send_tries") == 2, what=p.lines)


def test_a_model_ollama_runs_in_its_cloud_is_never_asked_and_the_asker_hears_why(pair, fake):
    p = pair()
    p.start()
    fake.remote = {"remote_host": "https://ollama.com:443", "remote_model": "gpt-oss:120b"}
    reply = p.ask("Hva er 2 + 2?")
    assert reply is not None and reply["kind"] == "error" and reply["code"] == "cloud", p.lines
    assert fake.calls == [], "the question never reached a model"


def test_a_key_that_may_not_ask_gets_nothing_and_the_model_is_never_asked(pair, fake):
    p = pair(allowed_keys=[Keys(bytes(range(64, 96))).public])
    p.start()
    assert p.ask("Hei?", wait=8) is None
    assert fake.calls == []
    until(lambda: any("(not_allowed)" in line for line in p.lines), what=p.lines)


def test_a_message_marked_as_sent_by_a_program_and_one_that_asks_nothing_are_never_answered(pair, fake):
    p = pair()
    p.start()
    p.a.send("model", "Hei?", data=dict(protocol.ask_data(protocol.new_id()), auto="replied"))
    p.a.send("model", "Bare en hilsen")
    until(lambda: sum("not answered" in line for line in p.lines) >= 2, what=p.lines)
    said = [line for line in p.lines if "not answered" in line]
    assert any("(automatic)" in line for line in said) and any("(not_an_ask)" in line for line in said)
    assert fake.calls == []


def test_a_stop_after_the_model_answered_sends_the_answer_at_the_next_start_without_the_model(pair, fake):
    p = pair()
    worker = p.open_worker()
    request_id = p.send_ask("Hva er 3 + 3?")
    p.receive_only(request_id)
    assert worker.answer_next() and p.job(request_id)["state"] == "ready"
    p.halt()
    p.start()
    reply = p.reply(request_id)
    assert reply is not None and reply["text"] == "Svar:\nHva er 3 + 3?", p.lines
    assert len(fake.calls) == 1


def test_a_route_made_readable_between_the_question_and_the_answer_stops_the_answer(pair, fake):
    """The routes are read again before each answer: one bound to a readable profile meanwhile gets nothing, and the
    job says why."""
    p = pair()
    worker = p.open_worker()
    request_id = p.send_ask("Et spørsmål som ikke skal ut i klartekst")
    p.receive_only(request_id)
    transports.profile_add(worker.rt, "open", readable=True)
    transports.unbind(worker.rt, "asker")
    transports.bind(worker.rt, "asker", "lan", "open")
    assert worker.answer_next() and worker.deliver_next()
    job = p.job(request_id)
    assert job["state"] == "failed" and job["note"] == "not_sealed", job
    assert p.reply(request_id, seconds=3) is None


def test_an_answer_ready_while_the_transport_waits_to_start_again_is_kept_and_goes_when_it_is_up(pair, fake, monkeypatch):
    """A transport between two starts has no carrier and is not down. The answer is not given up: it is tried again,
    as it was before the worker asked the transport what it carries, and it goes once the transport is up."""
    monkeypatch.setattr(worker_module, "NOT_SENT_RETRY", 0)
    p = pair()
    worker = p.open_worker()
    request_id = p.send_ask("Hva er 3 + 3?")
    p.receive_only(request_id)
    assert worker.answer_next() and p.job(request_id)["state"] == "ready"
    service = worker.rt.transport_service()
    with monkeypatch.context() as between:
        between.setattr(service, "_carrier", lambda name: None)
        assert worker.deliver_next()
    job = p.job(request_id)
    assert (job["state"], job["note"]) == ("ready", "transport_down"), job
    assert any("did not go (transport_down): tried again later" in line for line in p.lines), p.lines
    p.serve_until(lambda: p.job(request_id).get("state") == "delivered")
    reply = p.reply(request_id)
    assert reply is not None and reply["text"] == "Svar:\nHva er 3 + 3?", p.lines
    assert len(fake.calls) == 1


def test_an_answer_whose_transport_stops_for_good_before_the_send_is_kept_and_goes_after_a_new_start(pair, fake, monkeypatch):
    """The worker asks the transport what it carries and then sends. A transport that stops for good between the two
    gives transport_down from the send itself, before anything is in its outbox: nothing went. The answer is kept as
    when no session opened, stays ready for as long as that worker runs, and goes when the worker has started again."""
    monkeypatch.setattr(worker_module, "NOT_SENT_RETRY", 0)
    p = pair()
    worker = p.open_worker()
    request_id = p.send_ask("Hva er 3 + 3?")
    p.receive_only(request_id)
    assert worker.answer_next() and p.job(request_id)["state"] == "ready"
    service = worker.rt.transport_service()
    carries = service.limits
    asked = []

    def stops_after(*args, **kwargs):
        said = carries(*args, **kwargs)
        asked.append(said["via"])
        with service.lock:
            # As the core takes a transport that has stopped too many times: down until aamio starts again.
            while service.running["lan"]["down"] is None:
                service._crashed("lan", transports.TransportFailed("transport_down", "the process ended"))
        return said

    monkeypatch.setattr(service, "limits", stops_after)
    assert worker.deliver_next()
    job = p.job(request_id)
    assert asked == ["lan"] and (job["state"], job["note"]) == ("ready", "transport_down"), (asked, job, p.lines)
    assert any("did not go (transport_down): tried again later" in line for line in p.lines), p.lines
    # Down for as long as this worker runs: tried again, the transport says so itself and the answer stays ready.
    assert worker.deliver_next()
    job = p.job(request_id)
    assert asked == ["lan"] and (job["state"], job["note"], job["send_tries"]) == ("ready", "transport_down", 2), (asked, job)
    p.halt()
    p.start()
    reply = p.reply(request_id)
    assert reply is not None and reply["text"] == "Svar:\nHva er 3 + 3?", p.lines
    until(lambda: p.job(request_id)["state"] == "delivered", what="the answer was sent and never marked as delivered")
    assert len(fake.calls) == 1


def test_after_a_receipt_of_kind_3_the_answer_goes_again_at_once_in_a_new_session(pair, fake):
    """a started again keeps its state, and takes b's session as expired (contract 3, A6.8): the answer in it gets a
    receipt of kind 3, never stored there. The worker sends it again at once, in a new session, and a gets it."""
    p = pair()
    worker = p.open_worker()
    first = p.send_ask("Første spørsmål")
    p.serve_until(lambda: p.job(first).get("state") == "delivered")
    assert p.reply(first) is not None
    second = p.send_ask("Andre spørsmål")
    p.receive_only(second)
    p.restart_asker()
    assert worker.answer_next()
    assert worker.deliver_next()
    job = p.job(second)
    assert job["state"] == "ready" and job["ended"] == "not_stored" and job["resends"] == 1, (job, p.lines)
    assert worker.deliver_next()
    assert p.job(second)["state"] == "delivered", p.lines
    reply = p.reply(second)
    assert reply is not None and reply["text"] == "Svar:\nAndre spørsmål"
    assert len(fake.calls) == 2 and any("(not_stored)" in line for line in p.lines)


def test_after_a_receipt_of_kind_4_the_answer_waits_until_the_question_is_asked_again(pair, fake):
    """a started again without its transport state, as a device that keeps its sessions in memory: the answer in b's old
    session gets a receipt of kind 4. It may have arrived, so it is not sent again by itself. The same question asked
    again under its id gets it, without the model."""
    p = pair()
    worker = p.open_worker()
    first = p.send_ask("Første spørsmål")
    p.serve_until(lambda: p.job(first).get("state") == "delivered")
    assert p.reply(first) is not None
    second = p.send_ask("Andre spørsmål")
    p.receive_only(second)
    p.restart_asker(forget=True)
    assert worker.answer_next()
    assert worker.deliver_next()
    job = p.job(second)
    assert job["state"] == "uncertain" and job["ended"] == "session_unknown" and job["resends"] == 0, (job, p.lines)
    for _ in range(3):
        worker.step(wait=1)
    assert p.job(second)["send_tries"] == 1, "not sent again by itself"
    p.stop = threading.Event()
    p.thread = threading.Thread(target=worker.run, args=(p.stop,), daemon=True)
    p.thread.start()
    reply = p.ask("Andre spørsmål", request_id=second)
    assert reply is not None and reply["text"] == "Svar:\nAndre spørsmål", p.lines
    assert len(fake.calls) == 2, "the model answered each question once"


def test_the_command_line_asks_and_prints_the_answer(pair, fake, capsys, monkeypatch):
    p = pair()
    p.start()
    # The command line opens the asking home itself, and its transport takes the lan settings from the environment.
    p.a.close()
    for name, value in lan_variables(p.port_a, p.port_b).items():
        monkeypatch.setenv(name, value)
    code = main(["ask", "--home", str(p.root / "a"), "--host", NOWHERE, "model", "Hva er 5 + 5?", "--wait", "40", "--json"])
    out = capsys.readouterr()
    assert code == 0, (out.err, p.lines)
    said = json.loads(out.out)
    assert said["kind"] == "answer" and said["text"] == "Svar:\nHva er 5 + 5?" and said["re"] in said["asked_as"]
    assert "asking model as %s" % said["id"] in out.err


def test_the_command_line_says_the_id_to_ask_again_with_when_no_answer_comes(pair, fake, capsys, monkeypatch):
    p = pair(allowed_keys=[Keys(bytes(range(64, 96))).public])
    p.start()
    p.a.close()
    for name, value in lan_variables(p.port_a, p.port_b).items():
        monkeypatch.setenv(name, value)
    code = main(["ask", "--home", str(p.root / "a"), "--host", NOWHERE, "model", "Hei?", "--wait", "6"])
    out = capsys.readouterr()
    assert code == 4 and out.out == ""
    asked = out.err.split("asking model as ", 1)[1].split()[0]
    assert "Ask again with --id %s" % asked in out.err
    assert fake.calls == [], "a key that may not ask never reaches the model"


def test_the_reason_a_send_ended_is_read_from_the_note_the_installed_aamio_made():
    for why in ("not_stored", "session_unknown", "session_unknown_other"):
        note = Runtime.CARRIED_NOTES[why] % {"via": "lan", "wait": 30}
        assert ended_of({"status": "unknown", "via": "lan", "note": note}) == why
    assert ended_of({"status": "unknown", "via": "lan", "note": Runtime.CARRIED_NOTES["unknown"] % {"via": "lan", "wait": 30}}) is None
    assert ended_of({"status": "unknown", "via": "radio", "note": Runtime.CARRIED_NOTES["not_stored"] % {"via": "lan", "wait": 30}}) is None
    assert ended_of({"status": "confirmed", "via": "lan", "note": Runtime.CARRIED_NOTES["not_stored"] % {"via": "lan", "wait": 30}}) is None
    assert ended_of({"status": "unknown", "via": "lan", "ended": "session_unknown", "note": ""}) == "session_unknown", "a field of its own wins"


def write_config(path, p, **settings):
    values = {"home": p.config.home, "model": "test:1b", "allowed_keys": [p.a_key], "host": NOWHERE, "ollama_port": p.config.ollama_port}
    values.update(settings)
    lines = []
    for name, value in values.items():
        if isinstance(value, list):
            lines.append("%s = [%s]" % (name, ", ".join("'%s'" % item for item in value)))
        elif isinstance(value, int):
            lines.append("%s = %d" % (name, value))
        else:
            lines.append("%s = '%s'" % (name, value))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return str(path)


def test_doctor_says_what_to_do_for_each_problem_and_nothing_when_all_is_well(pair, fake, capsys, tmp_path, monkeypatch):
    p = pair()
    good = write_config(tmp_path / "good.toml", p)
    assert doctor(good, probe=True) == 0, capsys.readouterr().out
    out = capsys.readouterr().out
    assert "ok    asker may ask, over a sealed transport that takes" in out
    assert "ok    the model test:1b is installed" in out and "ok    the model answered a test question" in out
    assert "ok    the model test:1b has its weights on this machine" in out
    assert "no queue yet" in out

    fake.remote = {"remote_host": "https://ollama.com:443"}
    asked = len(fake.calls)
    assert doctor(good, probe=True) == 1
    out = capsys.readouterr().out
    assert "!!    Ollama runs test:1b in its cloud (https://ollama.com:443)" in out and "OLLAMA_NO_CLOUD=1" in out
    assert "test question" not in out and len(fake.calls) == asked, "no probe goes to a cloud model"
    with monkeypatch.context() as patched:
        # A run that started anyway would answer until stopped: here it fails at once instead.
        patched.setattr(Worker, "run", lambda self, stop: pytest.fail("run started with a cloud model"))
        assert main(["run", "--config", good]) == 2, "run does not start with a cloud model"
    assert len(fake.calls) == asked
    fake.remote = {}

    stranger = Keys(bytes(range(64, 96))).public
    bad = write_config(tmp_path / "bad.toml", p, model="other:7b", allowed_keys=[p.a_key, stranger])
    assert doctor(bad, probe=False) == 1
    out = capsys.readouterr().out
    assert "!!    the model other:7b is not installed here (installed: test:1b)" in out
    assert "!!    key %s may ask, but is no partner in the home" % stranger in out

    p.open_worker()
    assert doctor(good, probe=False) == 0
    out = capsys.readouterr().out
    assert "the home is in use" in out and "ok    queue: 0 waiting for the model" in out


def test_doctor_says_when_ollama_is_not_there_and_the_home_has_no_identity(tmp_path, capsys):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        path = tmp_path / "partner.toml"
        path.write_text("home = 'empty'\nmodel = 'test:1b'\nollama_port = %d\n" % port, encoding="utf-8")
        assert doctor(str(path), probe=False) == 1
    out = capsys.readouterr().out
    assert "is not an aamio home with an identity" in out and "Ollama does not answer on 127.0.0.1:%d (unreachable)" % port in out
    assert not (tmp_path / "empty").exists(), "doctor made no home"

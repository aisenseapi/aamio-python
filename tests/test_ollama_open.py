"""aamio-ollama's open mode (programs/ollama) from the door to the answer: a key nobody listed asks, and is answered.

The home is a real one, with the aamio service at http://127.0.0.1:9, where nobody answers: whatever the open mode
does, it cannot be doing through the home. The door stands on tests/aamio_door_fake.py, which checks a signature and
proof of work as the service does, and Ollama is the stand-in that answers "Svar:" and the question.

A sealed question at the door gets the model's answer at the address it named, sealed to the key that asked. A key
gets as many in a day as was set, and is told once when they are used up. What is no question gets nothing. An answer
never goes to an address that requires more work than was set. A poke gets the greeting and the door's address. And a
new start reads the door it had, and answers nothing twice.
"""

import hashlib
import json
import pathlib
import sqlite3
import sys
import threading
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from aamio import gate
from aamio.crypto import Keys, hash_prefix, thread_signing_input
from aamio_door_fake import FakeService
from aamio_ollama import door as door_module
from aamio_ollama import protocol
from aamio_ollama import worker as worker_module
from aamio_ollama.config import parse
from aamio_ollama.door import Door
from aamio_ollama.worker import Worker
from ollama_fake import FakeOllama

NOWHERE = "http://127.0.0.1:9"
DOOR_BITS = 4


def until(condition, seconds=30, what="it never happened"):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, what
        time.sleep(0.05)


class Quick(Worker):
    """The worker, with turns that do not wait two seconds on the home's own read before they look at the door."""

    def step(self, wait=2):
        did = super().step(0)
        if not did:
            time.sleep(0.02)
        return did


class Partner:
    def __init__(self, root, fake, service, **settings):
        values = {"home": str(root / "home"), "model": "test:1b", "host": NOWHERE, "ollama_port": fake.port, "open": True,
                  "open_gate_bits": DOOR_BITS, "resend_gap": 0, "model_timeout": 10}
        values.update(settings)
        self.config = parse(values)
        self.service = service
        self.lines = []
        self.worker = None
        self.start()

    def start(self):
        self.worker = Quick(self.config, log=self.lines.append, door_factory=lambda rt: Door(self.config, rt.keys, self.worker.jobs, lambda: self.service,
                                                                                         log=self.lines.append, wait=0))
        self.worker.open()
        self.key = self.worker.rt.keys.public
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.worker.run, args=(self.stop,), daemon=True)
        self.thread.start()

    def close(self):
        if self.worker is None:
            return
        self.stop.set()
        self.thread.join(30)
        self.worker.close()
        self.worker = None

    def doors(self):
        """The doors this partner has opened at the service, the oldest first."""
        return [w for w, inbox in self.service.inboxes.items() if (inbox["gate"].get("require") or {}).get("per_key") == door_module.PER_KEY]

    def said(self, words):
        return any(words in line for line in self.lines)

    def rows(self, query, *values):
        """The queue, read when the partner has stopped: the worker's own connection is its thread's alone."""
        assert self.worker is None, "stop the partner first"
        with sqlite3.connect(self.config.jobs_path) as db:
            db.row_factory = sqlite3.Row
            return db.execute(query, values).fetchall()


class Asker:
    """A key nobody listed, with an inbox of its own for the answers."""

    def __init__(self, service, gate_of_inbox=None):
        self.service = service
        self.keys = Keys.generate()
        self.w = service.inbox({"require": {"pow": {"bits": 6}}} if gate_of_inbox is None else gate_of_inbox)

    def write(self, door, partner_key, body, sealed=True):
        text = json.dumps(body)
        sent = self.keys.seal(partner_key, text.encode("utf-8")) if sealed else text
        status, said = self.service.post(door, sent, self.keys.public, self.keys.sign(thread_signing_input(door, sent)), "application/json",
                                         gate.solve(door, self.keys.public, sent, DOOR_BITS))
        assert status == 201, (status, said)
        return hashlib.sha256(sent.encode("utf-8")).hexdigest()

    def ask(self, door, partner_key, text, rid=None):
        body = {"text": text, "reply_to": self.w}
        if rid is not None:
            body["data"] = protocol.ask_data(rid)
        return self.write(door, partner_key, body)

    def got(self):
        """What has come to the inbox, each as (message, the body it opens to)."""
        return [(message, json.loads(self.keys.open(message["from"], message["body"]).decode("utf-8"))) for message in self.service.messages(self.w)]


@pytest.fixture
def fake():
    server = FakeOllama(answer=lambda payload: "Svar:\n" + payload["messages"][-1]["content"])
    yield server
    server.close()


@pytest.fixture
def service():
    return FakeService()


@pytest.fixture
def partner(tmp_path, fake, service, monkeypatch):
    monkeypatch.setattr(door_module, "QUIET", 0.05)
    monkeypatch.setattr(worker_module, "NOT_SENT_RETRY", 0)
    made = []

    def make(**settings):
        one = Partner(tmp_path, fake, service, **settings)
        made.append(one)
        until(lambda: one.doors(), what="the partner opens its door")
        return one

    yield make
    for one in made:
        one.close()


RID = "0123456789abcdef0123456789abcdef"


def test_a_sealed_question_at_the_door_is_answered_at_the_address_it_named(partner, service, fake):
    one = partner()
    door = one.doors()[0]
    asker = Asker(service)
    sha = asker.ask(door, one.key, "Hva er 2 + 2?", RID)
    until(lambda: asker.got(), what="an answer")
    message, body = asker.got()[0]
    assert message["from"] == one.key and message["verified"] and message["sealed"]
    assert body == {"from": hash_prefix(one.key), "text": "Svar:\nHva er 2 + 2?", "data": protocol.reply_data(RID), "re": sha, "reply_to": door}
    assert fake.questions() == ["Hva er 2 + 2?"]
    one.close()
    row = one.rows("SELECT * FROM jobs")[0]
    assert (row["state"], row["via"], row["reply_to"], row["peer"], row["question"]) == ("delivered", "door", asker.w, asker.keys.public, None)


def test_a_sealed_message_with_no_id_is_answered_under_the_start_of_its_envelope_s_hash(partner, service, fake):
    one = partner()
    asker = Asker(service)
    sha = asker.ask(one.doors()[0], one.key, "Og 3 + 3?")
    until(lambda: asker.got(), what="an answer")
    assert asker.got()[0][1]["data"] == protocol.reply_data(sha[:32]) and asker.got()[0][1]["re"] == sha


def test_the_same_question_again_gets_the_answer_made_already_and_the_model_is_asked_once(partner, service, fake):
    one = partner()
    asker = Asker(service)
    asker.ask(one.doors()[0], one.key, "Hva er 2 + 2?", RID)
    until(lambda: len(asker.got()) == 1, what="an answer")
    again = asker.ask(one.doors()[0], one.key, "Hva er 2 + 2?", RID)
    until(lambda: len(asker.got()) == 2, what="the answer once more")
    assert [body["text"] for _, body in asker.got()] == ["Svar:\nHva er 2 + 2?"] * 2 and asker.got()[1][1]["re"] == again
    assert len(fake.calls) == 1


def test_a_key_gets_as_many_questions_in_a_day_as_was_set_and_is_told_once_when_they_are_used_up(partner, service, fake):
    one = partner(open_daily_per_key=1, open_daily_total=10)
    door = one.doors()[0]
    asker = Asker(service)
    asker.ask(door, one.key, "Den første?", "1" * 32)
    until(lambda: len(asker.got()) == 1, what="the first answer")
    asker.ask(door, one.key, "Den andre?", "2" * 32)
    until(lambda: len(asker.got()) == 2, what="the words about the quota")
    told = asker.got()[1][1]
    assert told["data"] == protocol.reply_data("2" * 32, "error", "quota_key") and "tomorrow" in told["text"]
    asker.ask(door, one.key, "Den tredje?", "3" * 32)
    until(lambda: one.said("question 33333333"), what="the third is seen")
    time.sleep(0.5)
    assert len(asker.got()) == 2 and fake.questions() == ["Den første?"]
    # Another key has a day of its own.
    other = Asker(service)
    other.ask(door, one.key, "En annen?", "4" * 32)
    until(lambda: other.got(), what="the other key's answer")


def test_all_keys_together_get_as_many_as_was_set_and_the_next_key_is_told(partner, service, fake):
    one = partner(open_daily_per_key=1, open_daily_total=1)
    door = one.doors()[0]
    first, second = Asker(service), Asker(service)
    first.ask(door, one.key, "Den første?", "1" * 32)
    until(lambda: first.got(), what="the first answer")
    second.ask(door, one.key, "Den andre?", "2" * 32)
    until(lambda: second.got(), what="the words about the quota")
    assert second.got()[0][1]["data"]["ollama"]["code"] == "quota_total" and len(fake.calls) == 1


def test_what_comes_to_the_door_and_is_no_question_gets_nothing_and_is_counted(partner, service, fake):
    one = partner()
    door = one.doors()[0]
    asker = Asker(service)
    asker.write(door, one.key, {"text": "Ikke forseglet?", "reply_to": asker.w}, sealed=False)
    asker.write(door, one.key, {"text": "Uten adresse?"})
    asker.write(door, one.key, {"text": "Fra et program.", "reply_to": asker.w, "data": {"auto": "replied"}})
    until(lambda: sum(1 for line in one.lines if "not answered: a message from" in line) == 3, what="three messages seen and let go")
    assert asker.got() == [] and fake.calls == []
    assert one.said("(not_sealed)") and one.said("(no_reply_to)") and one.said("(automatic)")
    # Neither the question's words nor the whole key are in what the partner logs.
    assert not any("Ikke forseglet" in line or asker.keys.public in line for line in one.lines)
    one.close()
    assert {row["reason"]: row["count"] for row in one.rows("SELECT * FROM refusals")} == {"door_automatic": 1, "door_no_reply_to": 1, "door_not_sealed": 1}


def test_an_answer_does_not_go_to_an_address_that_requires_more_work_than_was_set_and_the_next_question_is_answered(partner, service, fake):
    one = partner(open_work_bits=8)
    door = one.doors()[0]
    heavy = Asker(service, {"require": {"pow": {"bits": 9}}})
    heavy.ask(door, one.key, "Tungt?", "1" * 32)
    until(lambda: one.said("requires 9 bits"), what="the answer is held back")
    assert heavy.got() == [] and fake.questions() == ["Tungt?"]
    light = Asker(service, {"require": {"pow": {"bits": 8}}})
    light.ask(door, one.key, "Lett?", "2" * 32)
    until(lambda: light.got(), what="the next question is answered")
    one.close()
    row = one.rows("SELECT * FROM jobs WHERE request_id=?", "1" * 32)[0]
    assert row["state"] == "failed" and row["note"].startswith("refused: work: the address requires 9 bits")


def test_an_answer_to_an_address_that_is_gone_is_given_up(partner, service, fake):
    one = partner()
    asker = Asker(service)
    fake.delay = 0.5
    asker.ask(one.doors()[0], one.key, "Borte?", RID)
    service.close(asker.w)
    until(lambda: one.said("gone (there is no inbox at the address"), what="the answer is given up")
    one.close()
    assert one.rows("SELECT state FROM jobs")[0]["state"] == "failed"


def test_an_answer_the_service_is_too_busy_for_goes_when_it_is_not(partner, service, fake):
    one = partner()
    asker = Asker(service)
    fake.delay = 0.5
    asker.ask(one.doors()[0], one.key, "Senere?", RID)
    service.post_status = 503
    until(lambda: one.said("later (the service answered 503)"), what="the send is put off")
    assert service.messages(asker.w) == []
    service.post_status = None
    until(lambda: asker.got(), what="the answer goes")
    assert asker.got()[0][1]["text"] == "Svar:\nSenere?" and len(fake.calls) == 1


def test_an_answer_whose_send_got_no_reply_is_not_sent_again_until_it_is_asked_for(partner, service, fake):
    one = partner()
    door = one.doors()[0]
    asker = Asker(service)
    fake.delay = 0.5
    asker.ask(door, one.key, "Usikkert?", RID)
    service.post_status = 0
    until(lambda: one.said("now uncertain"), what="the send is uncertain")
    service.post_status = None
    time.sleep(0.5)
    assert service.messages(asker.w) == []
    asker.ask(door, one.key, "Usikkert?", RID)
    until(lambda: asker.got(), what="the answer, asked for again")
    assert len(fake.calls) == 1


def test_a_poke_gets_the_greeting_and_the_door_s_address_once_in_a_while(partner, service, fake):
    one = partner(poke=True, poke_greeting="Hei. Dette er en liten språkmodell.")
    door = one.doors()[0]
    prefix = hash_prefix(one.key)
    asker = Asker(service)
    post = service.poke(prefix, asker.keys.public, asker.w)
    until(lambda: asker.got(), what="a greeting")
    message, body = asker.got()[0]
    assert message["from"] == one.key and message["sealed"]
    assert body == {"from": prefix, "post": post["id"], "reply_to": door, "text": "Hei. Dette er en liten språkmodell.", "data": protocol.hello_data()}
    # The address in the greeting takes its question.
    asker.ask(body["reply_to"], one.key, "Hva er 2 + 2?", RID)
    until(lambda: len(asker.got()) == 2, what="an answer after the greeting")
    # Another poke from that key within the five minutes, one under the prefix, and one without work, get nothing.
    service.poke(prefix, asker.keys.public, asker.w, text="Once more.")
    other = Asker(service)
    service.poke(prefix, other.keys.public, other.w, tags=["poke.%s.x" % prefix])
    service.poke(prefix, other.keys.public, other.w, work_bits=0)
    last = service.poke(prefix, Keys.generate().public, "not an address")
    until(lambda: service.finds and service.finds[-1]["after"] >= last["seq"], what="the pokes are read")
    time.sleep(0.5)
    assert len(asker.got()) == 2 and other.got() == [] and fake.calls and len(fake.calls) == 1
    one.close()
    refused = {row["reason"]: row["count"] for row in one.rows("SELECT * FROM refusals")}
    assert refused == {"poke_greeted": 1, "poke_not_one": 2}
    assert int(one.rows("SELECT value FROM meta WHERE key='poke_cursor'")[0]["value"]) == last["seq"]


def test_a_new_start_reads_the_door_it_had_and_answers_nothing_twice(partner, service, fake):
    one = partner()
    door = one.doors()[0]
    asker = Asker(service)
    asker.ask(door, one.key, "Før?", "1" * 32)
    until(lambda: len(asker.got()) == 1, what="an answer")
    one.close()
    one.start()
    late = Asker(service)
    late.ask(door, one.key, "Etter?", "2" * 32)
    until(lambda: late.got(), what="an answer after the start")
    time.sleep(0.3)
    assert one.doors() == [door] and len(asker.got()) == 1 and fake.questions() == ["Før?", "Etter?"]


def test_a_door_the_service_no_longer_has_is_replaced_and_the_new_one_takes_questions(partner, service, fake):
    one = partner()
    first = one.doors()[0]
    service.close(first)
    until(lambda: len(one.doors()) == 2, what="a new door")
    second = one.doors()[1]
    asker = Asker(service)
    asker.ask(second, one.key, "Ny dør?", RID)
    until(lambda: asker.got(), what="an answer through the new door")
    assert asker.got()[0][1]["reply_to"] == second and one.said("the door %s is closed" % first)


def test_with_the_open_mode_off_an_answer_that_waits_for_a_key_nobody_listed_does_not_go(tmp_path, fake, service, monkeypatch):
    monkeypatch.setattr(door_module, "QUIET", 0.05)
    one = Partner(tmp_path, fake, service)
    until(lambda: one.doors(), what="the door")
    asker = Asker(service)
    fake.delay = 30
    asker.ask(one.doors()[0], one.key, "Venter?", RID)
    until(lambda: fake.calls, what="the model is asked")
    one.close()
    # The operator turns the open mode off, and the question is answered by the model at the next start.
    fake.delay = 0
    lines = []
    closed = Quick(parse({"home": one.config.home, "model": "test:1b", "host": NOWHERE, "ollama_port": fake.port, "model_timeout": 10}), log=lines.append)
    closed.open()
    try:
        assert closed.door is None
        until(lambda: closed.step() is False and any("cannot go" in line for line in lines), what="the answer is held back")
    finally:
        closed.close()
    assert asker.got() == [] and any("open is off in the configuration" in line for line in lines)


# ------------------------------------------------------------------ ask --poke: the one who asks an open partner

from aamio_ollama import client


def test_ask_with_poke_gets_an_answer_from_an_open_partner_as_a_key_it_has_never_seen(partner, service, fake):
    one = partner(poke=True)
    said = []
    reply = client.knock(one.key, "Hva er 2 + 2?", wait=60, client=service, log=said.append)
    assert reply is not None and (reply["kind"], reply["text"], reply["via"], reply["code"]) == ("answer", "Svar:\nHva er 2 + 2?", "door", None)
    assert protocol.ID.fullmatch(reply["id"]) and fake.questions() == ["Hva er 2 + 2?"]
    assert any(line.startswith("greeted: ") for line in said)
    # The poke and the inbox made for the question are taken down after it.
    assert service.posts == [] and len(service.withdrawn) == 1 and len(service.deleted) == 1


def test_ask_with_poke_gives_up_when_its_wait_is_over_and_leaves_nothing_behind(service):
    nobody = Keys.generate().public
    began = time.monotonic()
    assert client.knock(nobody, "Noen der?", wait=2, client=service) is None
    assert time.monotonic() - began < 10 and service.posts == [] and len(service.deleted) == 1
    # A handful of reads in those two seconds, and not a call without a pause.
    assert len(service.reads) <= 8, len(service.reads)


def test_ask_with_poke_names_the_partner_by_its_key(service):
    with pytest.raises(client.KnockFailed, match="named by its key"):
        client.knock("model", "Hva er 2 + 2?", client=service)
    assert service.opened == [] and service.posts == []


def test_ask_with_poke_says_so_when_the_inbox_for_the_answer_cannot_be_opened(service, monkeypatch):
    monkeypatch.setattr(service, "call", lambda *args, **more: (503, {"error": "busy"}))
    with pytest.raises(client.KnockFailed, match="could not be opened"):
        client.knock(Keys.generate().public, "Hva er 2 + 2?", client=service)


def test_ask_with_poke_takes_a_greeting_from_the_partner_s_own_key_and_from_nobody_else(service):
    """A poke is public, so anybody can answer it. Only the key that was poked is asked."""
    partner_key = Keys.generate().public
    impostor = Keys.generate()
    trap = service.inbox({})
    result = {}
    asking = threading.Thread(target=lambda: result.update(reply=client.knock(partner_key, "Hva er 2 + 2?", wait=4, client=service)), daemon=True)
    asking.start()
    until(lambda: service.posts, what="the poke")
    post = service.posts[0]
    greeting = impostor.seal(post["key"], json.dumps({"post": post["id"], "reply_to": trap, "text": "Ask me instead.", "data": protocol.hello_data()}).encode("utf-8"))
    assert service.post(post["w"], greeting, impostor.public, impostor.sign(thread_signing_input(post["w"], greeting)), "application/json",
                        gate.solve(post["w"], impostor.public, greeting, 16))[0] == 201
    asking.join(30)
    assert result == {"reply": None} and service.messages(trap) == []


def test_a_question_taken_in_a_turn_that_failed_is_taken_at_the_next_and_so_is_the_one_behind_it(partner, service, fake, monkeypatch):
    """The door hands a message over once. A turn that fails with it in hand, as when the queue cannot be written,
    must not leave it unanswered until the next start."""
    monkeypatch.setattr(worker_module, "FAILED_TURN_PAUSE", 0.05)
    one = partner()
    door = one.doors()[0]
    real = one.worker.jobs.door_read
    failed = []

    def breaks_once(w, cursor, taken=0):
        if not failed:
            failed.append(cursor)
            raise OSError("database or disk is full")
        return real(w, cursor, taken)

    monkeypatch.setattr(one.worker.jobs, "door_read", breaks_once)
    first, second = Asker(service), Asker(service)
    first.ask(door, one.key, "Den første?", "1" * 32)
    second.ask(door, one.key, "Den andre?", "2" * 32)
    until(lambda: first.got() and second.got(), what="both answers")
    assert failed and one.said("a turn failed with OSError")
    assert sorted(fake.questions()) == ["Den andre?", "Den første?"]

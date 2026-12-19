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
import re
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
from aamio.crypto import Keys, board_signing_input, hash_prefix, thread_signing_input
from aamio_door_fake import FakeService, MixedKey
from aamio_ollama import cli
from aamio_ollama import client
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


class Died(BaseException):
    """The process ends here: what a test raises where it wants a stop that no code catches."""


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
        self.died = threading.Event()
        self.thread = threading.Thread(target=self.turns, daemon=True)
        self.thread.start()

    def turns(self):
        try:
            self.worker.run(self.stop)
        except Died:
            self.died.set()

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


def test_large_open_answer_fits_the_sealed_service_message(partner, service, fake):
    from aamio.runtime import MESSAGE_MAX_BYTES

    fake.answer = 'Blå 🌊\n"' * 6000
    one = partner(max_answer_bytes=65000)
    asker = Asker(service)
    asker.ask(one.doors()[0], one.key, "How is the sea?", RID)
    until(lambda: asker.got())
    message, body = asker.got()[0]
    assert message["verified"] and len(message["body"].encode("utf-8")) <= MESSAGE_MAX_BYTES
    assert protocol.json_size(body["text"]) > 45000 and body["text"].endswith("…")
    assert body["data"] == protocol.reply_data(RID)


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
    started = threading.Event()
    release = threading.Event()
    original_answer = fake.answer

    def answer(payload):
        if not started.is_set():
            started.set()
            if not release.wait(30):
                raise RuntimeError("test did not release the first model call")
        return original_answer(payload)

    fake.answer = answer
    one = Partner(tmp_path, fake, service, model_timeout=1)
    try:
        until(lambda: one.doors(), what="the door")
        asker = Asker(service)
        asker.ask(one.doors()[0], one.key, "Venter?", RID)
        assert started.wait(10), "the first HTTP chat did not reach the model"
        one.close()
    finally:
        release.set()
        one.close()

    row, = one.rows("SELECT state, note, model_tries, next_try_at FROM jobs")
    assert (row["state"], row["note"], row["model_tries"]) == ("received", "timeout", 1)
    assert asker.got() == [] and fake.questions() == ["Venter?"]
    lines = []
    config = parse({"home": one.config.home, "model": "test:1b", "host": NOWHERE, "ollama_port": fake.port, "model_timeout": 10})
    now = row["next_try_at"] - 1
    closed = Quick(config, clock=lambda: now, log=lines.append)
    closed.open()
    try:
        assert closed.door is None
        assert closed.jobs.claim_question() is None
        now = row["next_try_at"]
        until(lambda: closed.step() is False and any("cannot go" in line for line in lines), what="the answer is held back")
    finally:
        closed.close()
    assert asker.got() == [] and any("open is off in the configuration" in line for line in lines)
    assert fake.questions() == ["Venter?", "Venter?"]
    job, = one.rows("SELECT state, note, model_tries FROM jobs")
    assert tuple(job) == ("failed", "open is off", 2)


# ------------------------------------------------------------------ ask --poke: the one who asks an open partner


@pytest.mark.parametrize("link", [False, True])
def test_ask_with_poke_gets_an_answer_from_an_open_partner_as_a_key_it_has_never_seen(partner, service, fake, link):
    one = partner(poke=True)
    said = []
    target = client.poke_url(one.key) if link else one.key
    reply = client.knock(target, "Hva er 2 + 2?", wait=60, client=service, log=said.append)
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


def test_only_a_full_matching_poke_link_is_accepted_before_any_contact(service):
    key = Keys.generate().public
    prefix = hash_prefix(key)
    link = "https://poke.aamio.at/" + prefix + "#key=" + key
    assert client.poke_url(key) == link and client.poke_key(link) == key
    other = "12345678" if prefix != "12345678" else "abcdef01"
    for invalid in (link.replace(prefix, other, 1), link.split("#")[0], prefix, link + "&redirect=x",
                    link.replace("https:", "http:"), link.replace(".at/", ".at.example/"),
                    link.replace(".at/", ".at@localhost/"), link + "\n", ("A" * 42) + "B"):
        with pytest.raises(client.KnockFailed):
            client.knock(invalid, "never sent", client=service)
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
            raise sqlite3.OperationalError("database or disk is full")
        return real(w, cursor, taken)

    monkeypatch.setattr(one.worker.jobs, "door_read", breaks_once)
    first, second = Asker(service), Asker(service)
    first.ask(door, one.key, "Den første?", "1" * 32)
    second.ask(door, one.key, "Den andre?", "2" * 32)
    until(lambda: first.got() and second.got(), what="both answers")
    assert failed and one.said("a turn failed with OperationalError")
    assert sorted(fake.questions()) == ["Den andre?", "Den første?"]

def test_a_question_whose_taking_could_not_be_written_is_taken_at_the_next_turn_and_the_model_is_asked_once(partner, service, fake, monkeypatch):
    monkeypatch.setattr(worker_module, "FAILED_TURN_PAUSE", 0.05)
    one = partner()
    door = one.doors()[0]
    real = one.worker.jobs.take
    failed = []

    def breaks_once(*args, **more):
        if not failed:
            failed.append(1)
            raise sqlite3.OperationalError("database is locked")
        return real(*args, **more)

    monkeypatch.setattr(one.worker.jobs, "take", breaks_once)
    first, second = Asker(service), Asker(service)
    first.ask(door, one.key, "Den første?", "1" * 32)
    second.ask(door, one.key, "Den andre?", "2" * 32)
    until(lambda: first.got() and second.got(), what="both answers")
    time.sleep(0.3)
    assert failed and len(first.got()) == 1 and len(second.got()) == 1 and sorted(fake.questions()) == ["Den andre?", "Den første?"]
    one.close()
    assert [(row["cursor"], row["taken"]) for row in one.rows("SELECT * FROM doors")] == [(2, 2)]


@pytest.mark.parametrize("after", ["take", "door_read"])
def test_a_stop_while_a_question_is_taken_in_does_not_lose_it_and_it_is_answered_once(partner, service, fake, monkeypatch, after):
    """The process ends right after one write of taking a message in. How far the door is read was written first,
    and a stop right after it lost the question: the next start read on from behind it."""
    one = partner()
    door = one.doors()[0]
    real = getattr(one.worker.jobs, after)

    def then_dies(*args, **more):
        real(*args, **more)
        raise Died()

    monkeypatch.setattr(one.worker.jobs, after, then_dies)
    asker = Asker(service)
    asker.ask(door, one.key, "Før stoppet?", RID)
    until(one.died.is_set, what="the stop")
    assert asker.got() == []
    one.close()
    one.start()
    until(lambda: asker.got(), what="the answer after the start")
    time.sleep(0.3)
    assert len(asker.got()) == 1 and fake.questions() == ["Før stoppet?"]
    one.close()
    assert [(row["state"], row["asked"]) for row in one.rows("SELECT * FROM jobs")] == [("delivered", 2 if after == "take" else 1)]
    assert [(row["cursor"], row["taken"]) for row in one.rows("SELECT * FROM doors")] == [(1, 1)]


@pytest.mark.parametrize("after", ["greeting_new", "kept"])
def test_a_stop_while_a_poke_is_greeted_does_not_lose_the_greeting_and_it_comes_once(partner, service, fake, monkeypatch, after):
    """How far the pokes are read was written first, and a stop right after it left a poke that was never greeted."""
    one = partner(poke=True)
    prefix = hash_prefix(one.key)
    real = getattr(one.worker.jobs, after)

    def then_dies(*args, **more):
        said = real(*args, **more)
        if after == "kept" and len(args) < 2:
            # kept with a name alone reads a value, as the door does when it opens: the stop is after a write.
            return said
        raise Died()

    monkeypatch.setattr(one.worker.jobs, after, then_dies)
    asker = Asker(service)
    post = service.poke(prefix, asker.keys.public, asker.w)
    until(one.died.is_set, what="the stop")
    one.close()
    one.start()
    until(lambda: asker.got(), what="the greeting")
    until(lambda: service.finds[-1]["after"] >= post["seq"], what="the pokes are read past it")
    time.sleep(0.3)
    assert len(asker.got()) == 1 and asker.got()[0][1]["data"] == protocol.hello_data()


def test_a_poke_from_a_key_that_nothing_can_be_sealed_to_gets_nothing_and_the_next_is_greeted_and_answered(partner, service, fake):
    """Such a key signs, so the board takes its poke. The greeting cannot be sealed to it. That failed the turn, the
    poke was taken again at the next, and nobody was answered until the partner was started again (found 5 December
    2026, before 0.2.0 went out)."""
    one = partner(poke=True)
    prefix = hash_prefix(one.key)
    odd = MixedKey()
    trap = service.inbox({})
    body = json.dumps({"kind": "need", "title": "Poke", "text": "Hei.", "tags": ["poke." + prefix], "w": trap, "ttl": 600})
    status, post = service.board_post(body, odd.public, odd.sign(board_signing_input(odd.public, body)),
                                      gate.solve_board(odd.public, body, service.advised))
    assert status == 201 and post["work_bits"] == service.advised
    asker = Asker(service)
    service.poke(prefix, asker.keys.public, asker.w)
    until(lambda: asker.got(), what="a greeting for the one behind it")
    asker.ask(asker.got()[0][1]["reply_to"], one.key, "Og et spørsmål?", RID)
    until(lambda: len(asker.got()) == 2, what="an answer")
    assert service.messages(trap) == [] and one.said("poked, and was not told where the door is (refused: seal:")
    assert not any("a turn failed" in line for line in one.lines)
    one.close()
    assert {row["reason"]: row["count"] for row in one.rows("SELECT * FROM refusals")} == {"poke_refused": 1}


def test_a_message_from_a_key_that_nothing_opens_from_is_counted_and_the_one_behind_it_is_answered(partner, service, fake):
    """Guards what was so before the check of 5 December as well: the message is verified, and does not open."""
    one = partner()
    door = one.doors()[0]
    odd = MixedKey()
    sealed = Keys.generate().seal(one.key, b'{"text":"Hei?","reply_to":"aaaaaaaaaaaaaaaaaaaa"}')
    status, said = service.post(door, sealed, odd.public, odd.sign(thread_signing_input(door, sealed)), "application/json",
                                gate.solve(door, odd.public, sealed, DOOR_BITS))
    assert status == 201
    asker = Asker(service)
    asker.ask(door, one.key, "Bak den?", RID)
    until(lambda: asker.got(), what="an answer for the one behind it")
    assert one.said("at the door (not_opened)") and not any("a turn failed" in line for line in one.lines)


def test_what_fails_in_a_way_nobody_foresaw_is_left_out_once_and_what_came_behind_it_is_answered(partner, service, fake, monkeypatch):
    """Whatever a message does to the code that reads it, it does to itself alone. Handed back to be taken again, it
    failed every turn after, and nobody was answered."""
    monkeypatch.setattr(worker_module, "FAILED_TURN_PAUSE", 0.05)
    one = partner()
    door = one.doors()[0]
    real = protocol.parse_open
    seen = []

    def breaks_on_the_first(message, *rest):
        seen.append(message.get("seq"))
        if message.get("seq") == 1:
            raise ValueError("\x1b[31mnothing foresaw this")
        return real(message, *rest)

    monkeypatch.setattr(worker_module.protocol, "parse_open", breaks_on_the_first)
    first, second = Asker(service), Asker(service)
    first.ask(door, one.key, "Den første?", "1" * 32)
    second.ask(door, one.key, "Den andre?", "2" * 32)
    until(lambda: second.got(), what="the answer for the one behind it")
    time.sleep(0.3)
    said = [line for line in one.lines if "could not be taken" in line]
    # Said once, by where it was raised and with none of its words, which may quote what a stranger sent. Never tried again.
    assert len(said) == 1 and re.fullmatch(r"a message at the door could not be taken \(ValueError at test_ollama_open\.py line \d+\)\. "
                                           r"It is left out, and what came behind it is taken as before", said[0]), said
    assert not any("foresaw" in line or "\x1b" in line for line in one.lines)
    assert seen == [1, 2] and first.got() == [] and fake.questions() == ["Den andre?"]
    assert not any("a turn failed" in line for line in one.lines)
    one.close()
    assert {row["reason"]: row["count"] for row in one.rows("SELECT * FROM refusals")} == {"door_failed": 1}
    assert [(row["cursor"], row["taken"]) for row in one.rows("SELECT * FROM doors")] == [(2, 2)]
    # And the next start does not meet it again.
    one.start()
    late = Asker(service)
    late.ask(door, one.key, "Etter?", "3" * 32)
    until(lambda: late.got(), what="an answer after the start")
    assert seen == [1, 2, 3]


def test_what_is_left_out_while_the_queue_cannot_be_written_is_left_out_when_it_can(partner, service, fake, monkeypatch):
    monkeypatch.setattr(worker_module, "FAILED_TURN_PAUSE", 0.05)
    one = partner()
    door = one.doors()[0]
    real_parse, real_refused = protocol.parse_open, one.worker.jobs.refused
    failed = []

    def breaks_on_the_first(message, *rest):
        if message.get("seq") == 1:
            raise ValueError("nothing foresaw this")
        return real_parse(message, *rest)

    def breaks_once(reason):
        if not failed:
            failed.append(reason)
            raise sqlite3.OperationalError("database or disk is full")
        return real_refused(reason)

    monkeypatch.setattr(worker_module.protocol, "parse_open", breaks_on_the_first)
    monkeypatch.setattr(one.worker.jobs, "refused", breaks_once)
    first, second = Asker(service), Asker(service)
    first.ask(door, one.key, "Den første?", "1" * 32)
    second.ask(door, one.key, "Den andre?", "2" * 32)
    until(lambda: second.got(), what="the answer for the one behind it")
    assert failed == ["door_failed"] and one.said("a turn failed with OperationalError") and first.got() == []
    one.close()
    assert {row["reason"]: row["count"] for row in one.rows("SELECT * FROM refusals")} == {"door_failed": 1}


def test_an_answer_whose_send_fails_in_a_way_nobody_foresaw_is_given_up_and_said_and_the_next_goes(partner, service, fake, monkeypatch):
    """The address and the key of an answer are a stranger's to choose. A send that raised left the answer as being
    sent for as long as the partner ran, with nothing to say why."""
    monkeypatch.setattr(worker_module, "FAILED_TURN_PAUSE", 0.05)
    one = partner()
    door = one.doors()[0]
    real = one.worker.door.send
    failed = []

    def breaks_once(to, key, body):
        if not failed:
            failed.append(to)
            raise RuntimeError("Unexpected library error")
        return real(to, key, body)

    monkeypatch.setattr(one.worker.door, "send", breaks_once)
    first, second = Asker(service), Asker(service)
    first.ask(door, one.key, "Den første?", "1" * 32)
    until(lambda: one.said("refused (the send failed with RuntimeError at test_ollama_open.py line "), what="the answer is given up")
    second.ask(door, one.key, "Den andre?", "2" * 32)
    until(lambda: second.got(), what="the next answer")
    assert failed == [first.w] and first.got() == [] and not any("a turn failed" in line or "Unexpected library error" in line for line in one.lines)
    one.close()
    row = one.rows("SELECT * FROM jobs WHERE request_id=?", "1" * 32)[0]
    assert row["state"] == "failed" and re.fullmatch(r"refused: the send failed with RuntimeError at test_ollama_open\.py line \d+", row["note"])


@pytest.mark.parametrize("error, held", [
    (sqlite3.OperationalError("database or disk is full"), True),
    (sqlite3.OperationalError("database is locked"), True),
    (sqlite3.DatabaseError("database disk image is malformed"), True),
    (sqlite3.IntegrityError("UNIQUE constraint failed"), False),
    (sqlite3.InterfaceError("bad parameter"), False),
    (OverflowError("Python int too large to convert to SQLite INTEGER"), False),
    (OSError("no such file"), False),
    (RuntimeError("Unexpected library error"), False),
])
def test_only_a_queue_that_could_not_be_read_or_written_holds_what_came(error, held):
    assert worker_module.storage_failed(error) is held


def test_an_error_is_said_by_where_it_was_raised_and_never_by_its_words():
    try:
        raise ValueError("what a stranger sent")
    except ValueError as error:
        assert re.fullmatch(r"test_ollama_open\.py line \d+", worker_module.where_of(error))
    assert worker_module.where_of(ValueError("never raised")) == "nowhere known"


def test_the_number_of_a_message_is_read_whatever_stands_in_its_place():
    assert worker_module.seq_of({"seq": 7}) == 7 and worker_module.seq_of({"seq": "x"}) == 0 and worker_module.seq_of(None) == 0
    assert worker_module.seq_of({"seq": float("inf")}) == 0 and worker_module.seq_of({}) == 0 and worker_module.seq_of({"seq": [1]}) == 0


def test_ask_with_poke_shows_the_greeting_without_the_control_characters_in_it(partner, service, fake):
    one = partner(poke=True, poke_greeting="Hei.\x1b[2J Spør her.")
    said = []
    assert client.knock(one.key, "Hva er 2 + 2?", wait=60, client=service, log=said.append) is not None
    assert "greeted: Hei.?[2J Spør her." in said


def test_the_command_line_shows_an_answer_without_the_control_characters_in_it(capsys, monkeypatch):
    """An answer is a stranger's words, or a model's. An escape sequence in one cleared the screen of whoever asked,
    or set the title of the window."""
    reply = {"id": RID, "kind": "answer", "code": None, "text": "Fire.\x1b]0;owned\x07\x1b[2J\r\nOg fem.\t5", "re": "0" * 64, "sha256": "1" * 64,
             "via": "door", "asked": 1, "asked_as": [], "other_messages": 0}
    monkeypatch.setattr(cli.client, "knock", lambda *args, **more: dict(reply))
    assert cli.main(["ask", "--poke", "A" * 43, "Hva?"]) == 0
    assert capsys.readouterr().out == "Fire.?]0;owned??[2J\nOg fem.\t5\n"
    reply.update(kind="error", code="quota\x1b[31m", text="No.\x9b0m\x7f")
    assert cli.main(["ask", "--poke", "A" * 43, "Hva?"]) == 3
    assert capsys.readouterr().out == "error quota?[31m: No.?0m?\n"

    class NoHome:
        def __init__(self, **settings):
            pass

        def close(self):
            pass

    monkeypatch.setattr(cli, "Runtime", NoHome)
    monkeypatch.setattr(cli.client, "ask", lambda *args, **more: dict(reply, kind="answer", text="A\x1b[2JB"))
    assert cli.main(["ask", "model", "Hva?"]) == 0
    assert capsys.readouterr().out == "A?[2JB\n"


def test_an_answer_the_queue_could_not_write_down_is_made_again_at_the_next_turn(partner, service, fake, monkeypatch):
    """The model had answered, and the answer could not be written to the queue. The question stayed marked as with
    the model for as long as the partner ran, and asked again it was said to be on its way."""
    monkeypatch.setattr(worker_module, "FAILED_TURN_PAUSE", 0.05)
    one = partner()
    real = one.worker.jobs.answered
    failed = []

    def breaks_once(*args, **more):
        if not failed:
            failed.append(1)
            raise sqlite3.OperationalError("database is locked")
        return real(*args, **more)

    monkeypatch.setattr(one.worker.jobs, "answered", breaks_once)
    asker = Asker(service)
    asker.ask(one.doors()[0], one.key, "Skrevet ned?", RID)
    until(lambda: asker.got(), what="the answer, made again")
    time.sleep(0.3)
    assert failed and len(asker.got()) == 1 and fake.questions() == ["Skrevet ned?"] * 2
    assert one.said("after the turn that failed: 1 question(s) go to the model again, 0 were given up, and 0 answer(s) being sent are uncertain")


def test_an_answer_that_went_and_could_not_be_marked_so_is_uncertain_and_goes_again_when_asked_for(partner, service, fake, monkeypatch):
    monkeypatch.setattr(worker_module, "FAILED_TURN_PAUSE", 0.05)
    one = partner()
    door = one.doors()[0]
    real = one.worker.jobs.sent
    failed = []

    def breaks_once(*args, **more):
        if not failed:
            failed.append(1)
            raise sqlite3.OperationalError("database or disk is full")
        return real(*args, **more)

    monkeypatch.setattr(one.worker.jobs, "sent", breaks_once)
    asker = Asker(service)
    asker.ask(door, one.key, "Gikk det?", RID)
    until(lambda: one.said("after the turn that failed: 0 question(s) go to the model again, 0 were given up, and 1 answer(s) being sent are uncertain"),
          what="the answer is uncertain")
    assert len(asker.got()) == 1
    asker.ask(door, one.key, "Gikk det?", RID)
    until(lambda: len(asker.got()) == 2, what="the answer once more, asked for")
    assert fake.questions() == ["Gikk det?"]
    one.close()
    assert [row["state"] for row in one.rows("SELECT * FROM jobs")] == ["delivered"]


def test_a_greeting_whose_send_fails_in_a_way_nobody_foresaw_does_not_go_and_the_next_key_is_greeted(partner, service, fake, monkeypatch):
    one = partner(poke=True)
    prefix = hash_prefix(one.key)
    real = one.worker.door.send
    failed = []

    def breaks_once(to, key, body):
        if not failed:
            failed.append(to)
            raise RuntimeError("Unexpected library error")
        return real(to, key, body)

    monkeypatch.setattr(one.worker.door, "send", breaks_once)
    first, second = Asker(service), Asker(service)
    service.poke(prefix, first.keys.public, first.w)
    until(lambda: one.said("poked, and was not told where the door is (refused: the send failed with RuntimeError at test_ollama_open.py line "), what="the greeting is given up")
    service.poke(prefix, second.keys.public, second.w)
    until(lambda: second.got(), what="a greeting for the next key")
    assert failed == [first.w] and first.got() == [] and not any("a turn failed" in line or "could not be taken" in line for line in one.lines)


def test_a_turn_that_fails_is_said_in_the_queue_s_own_words_or_by_where_it_failed_and_never_in_a_message_s(partner, service, fake, monkeypatch):
    monkeypatch.setattr(worker_module, "FAILED_TURN_PAUSE", 0.05)
    one = partner()
    real = one.worker.follow_up
    failures = [ValueError("words that quote what a stranger sent"), sqlite3.OperationalError("database is locked")]

    def breaks_twice():
        if failures:
            raise failures.pop(0)
        return real()

    monkeypatch.setattr(one.worker, "follow_up", breaks_twice)
    asker = Asker(service)
    asker.ask(one.doors()[0], one.key, "Etter to feil?", RID)
    until(lambda: asker.got(), what="an answer after the two turns that failed")
    said = [line for line in one.lines if line.startswith("a turn failed")]
    assert len(said) == 2 and re.fullmatch(r"a turn failed with ValueError at test_ollama_open\.py line \d+\. The next comes in 0 s\.", said[0]), said
    assert said[1] == "a turn failed with OperationalError: database is locked. The next comes in 0 s."
    assert not any("stranger" in line for line in one.lines)


def test_a_greeting_the_service_was_too_busy_for_is_tried_again_and_goes_when_it_is_not(partner, service, fake, monkeypatch):
    """A greeting was tried once. One whose gate the service answered 429 or 503 for, as while it starts again, was
    given up, and whoever poked waited out its time for nothing (the first run from the wheel with a real model, 5
    December 2026). Nothing had gone, so the try is safe to make again."""
    # The queue counts whole seconds, so two of them are between one and two.
    monkeypatch.setattr(worker_module, "NOT_SENT_RETRY", 2)
    one = partner(poke=True)
    prefix = hash_prefix(one.key)
    asker, later = Asker(service), Asker(service)
    tries = []
    real = service.gate_timed

    def timed(w):
        tries.append((w, time.monotonic()))
        return real(w)

    service.gate_timed = timed
    service.gate_status = 429
    first = service.poke(prefix, asker.keys.public, asker.w)
    until(lambda: one.said("poked, and the greeting did not go (the gate of the address could not be read (429)); it is tried again in 2 s"), what="the first try")
    # Another poke is read meanwhile, and how far the pokes are read is not taken back by the try to come.
    service.gate_status = None
    second = service.poke(prefix, later.keys.public, later.w)
    until(lambda: asker.got() and later.got(), what="both greetings")
    time.sleep(0.3)
    mine = [at for w, at in tries if w == asker.w]
    assert len(mine) == 2 and mine[1] - mine[0] >= 0.9, "tried again when its time had come, and not before"
    assert len(asker.got()) == 1 and asker.got()[0][1]["data"] == protocol.hello_data() and asker.got()[0][1]["post"] == first["id"]
    one.close()
    assert one.rows("SELECT * FROM refusals") == []
    assert int(one.rows("SELECT value FROM meta WHERE key='poke_cursor'")[0]["value"]) == second["seq"]
    assert [(row["post"], row["state"], row["tries"]) for row in one.rows("SELECT * FROM greetings ORDER BY rowid")] == [(first["id"], "sent", 2), (second["id"], "sent", 1)]


def test_a_greeting_that_cannot_go_is_given_up_after_three_tries_and_the_next_key_is_greeted(partner, service, fake):
    one = partner(poke=True)
    prefix = hash_prefix(one.key)
    asker, other = Asker(service), Asker(service)
    tries = []
    real = service.gate_timed
    service.gate_timed = lambda w: tries.append(w) or (503, {"error": "starting"}, None)
    service.poke(prefix, asker.keys.public, asker.w)
    until(lambda: one.said("poked, and was not told where the door is (later: the gate of the address could not be read (503))"), what="the greeting is given up")
    time.sleep(0.3)
    assert tries == [asker.w] * 3 and asker.got() == []
    service.gate_timed = real
    service.poke(prefix, other.keys.public, other.w)
    until(lambda: other.got(), what="a greeting for the next key")
    one.close()
    assert {row["reason"]: row["count"] for row in one.rows("SELECT * FROM refusals")} == {"poke_later": 1}
    # One greeting begun for each poke, however many tries it took.
    assert one.rows("SELECT greeted FROM open_days WHERE peer='*'")[0]["greeted"] == 2


def test_an_answer_the_service_took_and_answered_502_to_is_uncertain_and_comes_once(partner, service, fake):
    """The inbox stored the answer, and something on the way back answered 502. That was taken as nothing sent: the
    answer went again at the next round, and whoever asked had two readable answers to one question (a review of 5
    December 2026). It may have arrived, so it is not sent again by itself, at the next round or after a start."""
    one = partner()
    door = one.doors()[0]
    asker = Asker(service)
    fake.delay = 0.5
    asker.ask(door, one.key, "En gang?", RID)
    service.stored_then = [502]
    until(lambda: one.said("unknown (the service answered 502 after the message went out, so it may have arrived), now uncertain"), what="the send is uncertain")
    time.sleep(0.5)
    assert len(asker.got()) == 1 and service.stored_then == []
    one.close()
    assert [(row["state"], row["transport_outcome"]) for row in one.rows("SELECT * FROM jobs")] == [("uncertain", "unknown")]
    one.start()
    time.sleep(1)
    assert len(asker.got()) == 1 and fake.questions() == ["En gang?"]
    # Asked for again, it goes again: that is the asker's own doing, and the model is not asked.
    asker.ask(door, one.key, "En gang?", RID)
    until(lambda: len(asker.got()) == 2, what="the answer, asked for again")
    assert len(fake.calls) == 1


def test_an_answer_whose_gate_could_not_be_read_goes_when_it_can_and_comes_once(partner, service, fake):
    """The control beside the one above: nothing went, so the answer is tried again by itself."""
    one = partner()
    asker = Asker(service)
    fake.delay = 0.5
    asker.ask(one.doors()[0], one.key, "Senere?", RID)
    service.gate_status = 503
    until(lambda: one.said("later (the gate of the address could not be read (503))"), what="the send is put off")
    assert service.messages(asker.w) == []
    service.gate_status = None
    until(lambda: asker.got(), what="the answer goes")
    time.sleep(0.3)
    assert len(asker.got()) == 1 and asker.got()[0][1]["text"] == "Svar:\nSenere?" and len(fake.calls) == 1


def test_a_greeting_the_service_took_and_answered_502_to_comes_once(partner, service, fake):
    """Tried three times, each try was stored and answered 502, and whoever poked had three greetings to one post (a
    review of 5 December 2026)."""
    one = partner(poke=True)
    prefix = hash_prefix(one.key)
    asker, other = Asker(service), Asker(service)
    service.stored_then = [502, 502, 502]
    post = service.poke(prefix, asker.keys.public, asker.w)
    until(lambda: one.said("poked, and the greeting may or may not have arrived (the service answered 502 after the message went out, so it may have arrived). It is not sent again"),
          what="the greeting is uncertain")
    time.sleep(0.5)
    assert len(asker.got()) == 1 and asker.got()[0][1]["post"] == post["id"] and service.stored_then == [502, 502]
    # It may have arrived, so another poke from that key within the gap gets none. Another key is greeted as before.
    service.stored_then = []
    service.poke(prefix, asker.keys.public, asker.w, text="Once more.")
    service.poke(prefix, other.keys.public, other.w)
    until(lambda: other.got(), what="a greeting for the next key")
    assert len(asker.got()) == 1
    one.close()
    assert {row["reason"]: row["count"] for row in one.rows("SELECT * FROM refusals")} == {"poke_greeted": 1, "poke_unknown": 1}
    assert [(row["state"], row["tries"]) for row in one.rows("SELECT * FROM greetings ORDER BY rowid")] == [("uncertain", 1), ("sent", 1)]


def test_a_stop_after_the_inbox_took_a_greeting_and_before_it_was_marked_as_sent_leaves_one_greeting(partner, service, fake, monkeypatch):
    """The greeting was sent before anything was written down for it. A stop between the two met the poke again at the
    next start, and sent a second greeting (a review of 5 December 2026)."""
    one = partner(poke=True)
    prefix = hash_prefix(one.key)
    real = one.worker.door.send

    def then_dies(to, key, body):
        real(to, key, body)
        raise Died()

    monkeypatch.setattr(one.worker.door, "send", then_dies)
    asker = Asker(service)
    post = service.poke(prefix, asker.keys.public, asker.w)
    until(one.died.is_set, what="the stop")
    assert len(asker.got()) == 1
    one.close()
    one.start()
    until(lambda: service.finds[-1]["after"] >= post["seq"], what="the pokes are read past it")
    time.sleep(1)
    assert len(asker.got()) == 1 and one.said("after the last stop: 1 greeting(s) were being sent, may have arrived, and are not sent again")
    one.close()
    assert [(row["post"], row["state"], row["note"]) for row in one.rows("SELECT * FROM greetings")] == [(post["id"], "uncertain", "stopped while sending")]


def test_a_greeting_that_did_not_go_before_a_stop_goes_after_the_start(partner, service, fake, monkeypatch):
    """The try to come was kept in memory, and how far the pokes are read was written down: after a start there was
    neither a greeting nor a poke to greet (a review of 5 December 2026)."""
    monkeypatch.setattr(worker_module, "NOT_SENT_RETRY", 1)
    one = partner(poke=True)
    prefix = hash_prefix(one.key)
    asker = Asker(service)
    service.gate_status = 503
    post = service.poke(prefix, asker.keys.public, asker.w)
    until(lambda: one.said("it is tried again in 1 s"), what="the first try")
    one.close()
    assert asker.got() == [] and [(row["state"], row["tries"]) for row in one.rows("SELECT * FROM greetings")] == [("waiting", 1)]
    service.gate_status = None
    one.start()
    until(lambda: asker.got(), what="the greeting after the start")
    time.sleep(0.5)
    assert len(asker.got()) == 1 and asker.got()[0][1]["post"] == post["id"]


def test_a_partner_that_writes_to_the_door_is_answered_as_any_key_there_whatever_allow_https_says(partner, service, fake):
    """allow_https is about a partner's answer over its route. At the door a listed key is one more key: it named an
    address, and is answered there."""
    asker = Asker(service)
    one = partner(allowed_keys=[asker.keys.public], allow_https=False)
    asker.ask(one.doors()[0], one.key, "Som partner?", RID)
    until(lambda: asker.got(), what="an answer at the address it named")
    one.close()
    assert [(row["via"], row["state"]) for row in one.rows("SELECT * FROM jobs")] == [("door", "delivered")]


def test_ask_with_poke_takes_the_greeting_to_its_own_poke_and_no_other(service):
    """The inbox for the answer is named on a public post, so the partner can be made to write a greeting there for a
    post that is somebody else's. Such a greeting, from the right key, was taken and its address used."""
    bot = Keys.generate()
    trap, door = service.inbox({}), service.inbox({})
    result = {}
    asking = threading.Thread(target=lambda: result.update(reply=client.knock(bot.public, "Hva er 2 + 2?", wait=6, client=service)), daemon=True)
    asking.start()
    until(lambda: service.posts, what="the poke")
    post = service.posts[0]

    def greet(post_id, address):
        sealed = bot.seal(post["key"], json.dumps({"post": post_id, "reply_to": address, "text": "Ask here.", "data": protocol.hello_data()}).encode("utf-8"))
        assert service.post(post["w"], sealed, bot.public, bot.sign(thread_signing_input(post["w"], sealed)), "application/json",
                            gate.solve(post["w"], bot.public, sealed, 16))[0] == 201

    greet("p0000000000000000999", trap)
    time.sleep(1.5)
    assert service.messages(trap) == [] and service.messages(door) == []
    greet(post["id"], door)
    until(lambda: service.messages(door), what="the question at the door its own greeting named")
    asking.join(30)
    assert service.messages(trap) == [] and len(service.messages(door)) == 1


def test_ask_with_poke_posts_nothing_when_the_board_does_not_say_what_work_it_advises(service):
    """Read as no work advised, the poke was posted without any, where a partner asks the board only for pokes that
    carry it."""
    service.find_status = 0
    with pytest.raises(client.KnockFailed, match="did not say what work it advises"):
        client.knock(Keys.generate().public, "Hva er 2 + 2?", wait=4, client=service)
    assert service.posts == [] and len(service.deleted) == 1


def test_ask_with_poke_does_not_send_the_question_to_a_door_whose_gate_it_could_not_read(partner, service, fake):
    """Read as a door without a gate, the question was sent without work and refused."""
    one = partner(poke=True)
    door = one.doors()[0]
    real = service.gate_timed
    service.gate_timed = lambda w: (503, {"error": "busy"}, None) if w == door else real(w)
    with pytest.raises(client.KnockFailed, match=r"the gate of the door could not be read \(503\), so the question was not sent"):
        client.knock(one.key, "Hva er 2 + 2?", wait=30, client=service)
    assert service.messages(door) == [] and fake.calls == []


def test_ask_with_poke_says_when_it_is_not_known_whether_the_question_arrived_and_waits_for_the_answer(partner, service, fake):
    one = partner(poke=True)
    door = one.doors()[0]
    real = service.post

    def lost_on_the_way_back(w, *rest, **more):
        status, said = real(w, *rest, **more)
        return (502, {"error": "bad gateway"}) if w == door and status == 201 else (status, said)

    service.post = lost_on_the_way_back
    notes = []
    reply = client.knock(one.key, "Hva er 2 + 2?", wait=60, client=service, notes=notes)
    assert reply is not None and reply["text"] == "Svar:\nHva er 2 + 2?"
    assert notes == ["it is not known whether the question arrived at the door (502)"]


def test_ask_with_poke_wants_the_board_named_when_the_service_is_not_the_public_one(monkeypatch):
    """The board is named apart from the service. With --host alone the poke would have gone to the public board."""
    monkeypatch.delenv("AAMIO_BOARD", raising=False)
    monkeypatch.delenv("AAMIO_HOST", raising=False)
    with pytest.raises(client.KnockFailed, match="no board is named"):
        client.knock(Keys.generate().public, "Hva er 2 + 2?", host="http://127.0.0.1:9", wait=2)
    monkeypatch.setenv("AAMIO_HOST", "http://127.0.0.1:9")
    with pytest.raises(client.KnockFailed, match="no board is named"):
        client.knock(Keys.generate().public, "Hva er 2 + 2?", wait=2)
    # Named, the call goes on, and here it finds nobody to open an inbox with.
    with pytest.raises(client.KnockFailed, match="could not be opened"):
        client.knock(Keys.generate().public, "Hva er 2 + 2?", board="http://127.0.0.1:9", wait=2)


def test_the_command_line_says_that_every_run_with_poke_is_a_new_asker(capsys, monkeypatch):
    seen = {}

    def knocked(*args, **more):
        seen.update(more)
        more["notes"].append("it is not known whether the question arrived at the door (502)")
        return None

    monkeypatch.setattr(cli.client, "knock", knocked)
    assert cli.main(["ask", "--poke", "A" * 43, "Hva?", "--id", RID, "--board", "https://board.example", "--wait", "3"]) == 4
    said = capsys.readouterr().err
    assert seen["board"] == "https://board.example" and seen["request_id"] == RID
    assert "every run asks as a new key, so --id names this question and does not get the answer to an earlier run" in said
    assert "it is not known whether the question arrived at the door (502)" in said
    assert "The same command asks again, as a new key, and so as a new question to the partner." in said


def test_a_post_that_has_no_id_of_its_own_gets_no_greeting(partner, service, fake):
    """A greeting is kept by the id of its post. A post the board hands over without one, or with one that is no id,
    is no poke."""
    one = partner(poke=True)
    prefix = hash_prefix(one.key)
    asker, other = Asker(service), Asker(service)
    with service.lock:
        for seq, post_id in ((1001, None), (1002, "p" * 65)):
            service.posts.append({"id": post_id, "seq": seq, "kind": "need", "title": "Poke", "text": "Hei.", "tags": ["poke." + prefix], "key": asker.keys.public,
                                  "w": asker.w, "work_bits": 16, "expire_at": int(time.time()) + 900})
    service.poke(prefix, other.keys.public, other.w)
    until(lambda: other.got(), what="a greeting for the post that has an id")
    time.sleep(0.3)
    assert asker.got() == []
    one.close()
    assert {row["reason"]: row["count"] for row in one.rows("SELECT * FROM refusals")} == {"poke_not_one": 2}
    assert len(one.rows("SELECT * FROM greetings")) == 1


def test_a_question_at_the_door_that_finds_the_queue_full_is_told_so_and_taken_when_asked_again(partner, service, fake):
    """One who asks through the door asks once. A full queue tells it so, rather than letting it wait out its time,
    and the same question asked again when there is room is answered (a queue test, 17 December 2026)."""
    one = partner(max_pending=1, max_pending_per_peer=1)
    door = one.doors()[0]
    first, second, third = Asker(service), Asker(service), Asker(service)
    fake.delay = 1.5
    first.ask(door, one.key, "Den første?", "1" * 32)
    until(lambda: len(fake.calls) == 1, what="the model at work on the first question")
    # While the model works the worker reads nothing, so the next two come in one read: one is taken, one finds it full.
    second.ask(door, one.key, "Den andre?", "2" * 32)
    third.ask(door, one.key, "Den tredje?", "3" * 32)
    until(lambda: third.got(), what="the words about the full queue")
    told = third.got()[0][1]
    assert (told["data"]["ollama"]["kind"], told["data"]["ollama"]["code"], told["data"]["ollama"]["id"]) == ("error", "busy", "3" * 32)
    assert one.said("the queue is full") and one.said("and it is told so")
    fake.delay = 0
    until(lambda: first.got() and second.got(), what="the two questions that were taken answered")
    third.ask(door, one.key, "Den tredje?", "3" * 32)
    until(lambda: len(third.got()) == 2, what="the third question answered when asked again")
    answer = third.got()[1][1]
    assert answer["data"]["ollama"]["kind"] == "answer" and "Den tredje?" in answer["text"] and len(fake.calls) == 3
    one.close()
    assert [tuple(row) for row in one.rows("SELECT reason, count FROM refusals WHERE reason LIKE '%full'")] == [("door_full", 1)]

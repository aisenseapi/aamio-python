"""aamio ask: one question to an open model partner, asked as a key made for it, with nothing but aamio.

The partner here is the real aamio-ollama worker with the open mode on, against the service double and a fake Ollama,
the same one the open-door tests run, so the asking side in the core is held to the bot that runs in the field.
"""

import json
import pathlib
import sys
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from aamio import ask, cli
from aamio.crypto import Keys, hash_prefix
from test_ollama_open import fake, partner, service  # noqa: F401  the open-door fixtures: worker, service double, fake Ollama


@pytest.mark.parametrize("by", ["link", "key"])
def test_an_open_partner_named_by_its_link_or_its_key_answers(partner, service, fake, by):
    one = partner(poke=True)
    target = ask.link_of(one.key) if by == "link" else one.key
    reply = ask.ask(target, "Hva er 2 + 2?", wait=60, client=service)
    assert reply["kind"] == "answer" and "Hva er 2 + 2?" in reply["text"] and reply["code"] is None
    assert ask.ID.fullmatch(reply["id"]) and reply["prefix"] == hash_prefix(one.key) and reply["partner"] == one.key
    assert reply["via"] == "door" and len(reply["re"]) == 64 and len(fake.calls) == 1
    # The poke and the inbox were for this one question, and both are gone.
    assert service.withdrawn and service.deleted and not service.posts


def test_the_shortcut_is_looked_up_once_and_the_link_it_gives_is_checked_before_anything_goes(partner, service, fake):
    one = partner(poke=True)
    asked = []

    def find():
        asked.append(True)
        return ask.link_of(one.key)

    reply = ask.ask(ask.ALIAS, "Hva er 3 + 3?", wait=60, client=service, find=find)
    assert asked == [True] and reply["kind"] == "answer" and reply["partner"] == one.key


def test_a_target_that_names_no_partner_stops_before_any_contact(service):
    key = Keys.generate().public
    prefix = hash_prefix(key)
    link = ask.link_of(key)
    other = "12345678" if prefix != "12345678" else "abcdef01"
    for wrong in (link.replace(prefix, other, 1), link.split("#")[0], prefix, link + "&redirect=x", link.replace("https:", "http:"),
                  link.replace(".at/", ".at.example/"), link.replace(".at/", ".at@localhost/"), link + "\n", ("A" * 42) + "B", "", " " + key):
        with pytest.raises(ask.AskFailed):
            ask.ask(wrong, "never sent", client=service)
    for given in (link.replace(prefix, other, 1), "https://example.org/", ""):
        with pytest.raises(ask.AskFailed):
            ask.ask(ask.ALIAS, "never sent", client=service, find=lambda given=given: given)
    with pytest.raises(ask.AskFailed):
        ask.ask(key, "   ", client=service)
    assert service.opened == [] and service.posts == []


def test_no_answer_in_time_is_none_and_the_poke_and_the_inbox_are_taken_down(service):
    notes = []
    assert ask.ask(Keys.generate().public, "Er det noen der?", wait=2, client=service, notes=notes) is None
    assert len(service.withdrawn) == 1 and len(service.deleted) == 1 and not service.posts and notes == []


@pytest.mark.parametrize("status", [404, 410])
def test_a_door_that_is_gone_when_its_gate_is_asked_gets_no_question(partner, service, fake, monkeypatch, status):
    door_that_closes(service, monkeypatch, before=True, status=status)
    with pytest.raises(ask.AskFailed, match="the door the greeting named is gone .%d.: ask again" % status):
        ask.ask(partner(poke=True).key, "Hva er 2 + 2?", wait=60, client=service)
    assert not fake.calls and service.withdrawn and not service.posts


def test_a_door_that_closes_after_its_gate_has_answered_gets_no_question(partner, service, fake, monkeypatch):
    door_that_closes(service, monkeypatch, before=False, status=404)
    with pytest.raises(ask.AskFailed, match="the door the greeting named is gone .412.: ask again"):
        ask.ask(partner(poke=True).key, "Hva er 2 + 2?", wait=60, client=service)
    assert not fake.calls and service.withdrawn and not service.posts


def test_a_door_opened_again_at_the_same_address_is_another_door(partner, service, fake, monkeypatch):
    # The question is for the door that sent the greeting. What is opened there since gets no question it did not ask for.
    replaced = []

    def another(w):
        replaced.append(w)
        with service.lock:
            service.inboxes[w] = dict(service.inboxes[w], messages=[], instance=service.instance())

    door_that_closes(service, monkeypatch, before=False, status=404, end=another)
    with pytest.raises(ask.AskFailed, match="the door the greeting named is gone .412.: ask again"):
        ask.ask(partner(poke=True).key, "Hva er 2 + 2?", wait=60, client=service)
    assert len(replaced) == 1 and service.inboxes[replaced[0]]["messages"] == []
    assert not fake.calls and service.withdrawn and not service.posts


@pytest.mark.parametrize("status", [404, 410])
def test_a_question_answered_as_for_a_door_that_has_expired_is_told_as_that(partner, service, fake, monkeypatch, status):
    # Also what a service without write-expect answers when the door ran out between the look at its gate and the question.
    real, opened, mine = service.post, service.call, []

    def call(method, path, *given, **more):
        mine.append(path.strip("/"))
        return opened(method, path, *given, **more)

    # The partner's greeting goes to the inbox of the one who asks, and that one is there.
    monkeypatch.setattr(service, "call", call)
    monkeypatch.setattr(service, "post", lambda w, *given, **more: real(w, *given, **more) if w in mine else (status, {"error": "Thread has expired"}))
    with pytest.raises(ask.AskFailed, match="the door the greeting named is gone .%d.: ask again" % status):
        ask.ask(partner(poke=True).key, "Hva er 2 + 2?", wait=60, client=service)
    assert not fake.calls and service.withdrawn and not service.posts


@pytest.mark.parametrize("answer", [
    (0, {"error": "no response"}), (429, {"error": "Too many reads"}), (503, None), (404, {"error": "Not found"}), (404, {"error": "No thread", "w": "b" * 20}),
    (200, "<html>"), (200, []),
])
def test_a_gate_that_cannot_be_read_is_asked_again_and_without_it_no_question_is_sent(partner, service, fake, monkeypatch, answer):
    # It is not a door without conditions, and not one that is gone.
    looks, waited = unreadable_door(service, monkeypatch, answer, times=9)
    with pytest.raises(ask.AskFailed, match="the gate of the door could not be read .%d., so the question was not sent" % answer[0]):
        ask.ask(partner(poke=True).key, "Hva er 2 + 2?", wait=60, client=service)
    assert (len(looks), waited) == (4, [2, 2, 2]) and not fake.calls and service.withdrawn and not service.posts


def test_a_gate_that_is_read_at_the_second_try_is_enough(partner, service, fake, monkeypatch):
    looks, waited = unreadable_door(service, monkeypatch, (503, None), times=1)
    assert ask.ask(partner(poke=True).key, "Hva er 2 + 2?", wait=60, client=service)["kind"] == "answer"
    assert (len(looks), waited) == (2, [2]) and len(fake.calls) == 1


def test_with_no_time_left_for_another_try_at_the_gate_there_is_none(partner, service, fake, monkeypatch):
    # The time for the question runs out as the gate is asked.
    looks, waited = unreadable_door(service, monkeypatch, (503, None), times=9)
    with pytest.raises(ask.AskFailed, match="the gate of the door could not be read .503., so the question was not sent"):
        ask.ask(partner(poke=True).key, "Hva er 2 + 2?", wait=60, client=service, clock=lambda: time.monotonic() + (59 if looks else 0))
    assert (len(looks), waited) == (1, []) and not fake.calls and service.withdrawn and not service.posts


def unreadable_door(service, monkeypatch, answer, times):
    """The gate of the partner's door answers something else, so many times. What comes back is each look, and how long was waited between them."""
    real, opened = service.gate_timed, service.call
    mine, looks, waited = [], [], []

    def call(method, path, *given, **more):
        mine.append(path.strip("/"))
        return opened(method, path, *given, **more)

    def gate_timed(w):
        if w in mine:
            return real(w)
        looks.append(w)
        return answer + (None,) if len(looks) <= times else real(w)

    class Clock:
        # The time as ask sees it, with the pause between two tries passed over. The partner waits as it does.
        def __getattr__(self, name):
            return getattr(time, name)

        def sleep(self, seconds):
            waited.append(seconds) if looks and len(looks) <= times else time.sleep(seconds)

    monkeypatch.setattr(service, "call", call)
    monkeypatch.setattr(service, "gate_timed", gate_timed)
    monkeypatch.setattr(ask, "time", Clock())
    return looks, waited


def door_that_closes(service, monkeypatch, before, status, end=None):
    """The partner's door closes as the one who asks reads its gate, before the answer or right after it."""
    end = end or (lambda w: service.close(w, status))
    real, opened = service.gate_timed, service.call
    mine = []

    def call(method, path, *given, **more):
        mine.append(path.strip("/"))
        return opened(method, path, *given, **more)

    def gate_timed(w):
        # The partner reads the gate of the inbox for the answer, and that one stays open.
        door = w not in mine
        if door and before:
            end(w)
        answer = real(w)
        if door and not before:
            end(w)
        return answer

    monkeypatch.setattr(service, "call", call)
    monkeypatch.setattr(service, "gate_timed", gate_timed)


def test_only_the_greeting_to_this_poke_and_the_answer_to_this_question_count():
    hello = {"text": "hi", "post": "p1", "reply_to": "a" * 20, "data": {"ollama": {"v": 1, "kind": "hello"}}}
    assert ask.greets(hello, "p1") and not ask.greets(hello, "p2")
    assert not ask.greets(dict(hello, reply_to="https://elsewhere.example/"), "p1")
    assert not ask.greets(dict(hello, data={"ollama": {"v": "1", "kind": "hello"}}), "p1")
    rid, sha = "1" * 32, "ab" * 32
    answer = {"text": "33", "re": sha, "data": {"ollama": {"v": 1, "kind": "answer", "id": rid}}}
    assert ask.answers(answer, rid, sha)
    assert not ask.answers(answer, "2" * 32, sha) and not ask.answers(answer, rid, "cd" * 32)
    assert not ask.answers(dict(answer, text="  "), rid, sha) and not ask.answers(dict(answer, re=None), rid, sha)
    assert ask.answers(dict(answer, data={"ollama": {"v": 1, "kind": "error", "id": rid, "code": "busy"}}), rid, sha)


def test_the_command_line_answers_as_json_with_one_exit_code_for_each_way_it_ends(partner, service, fake, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(ask, "AamioClient", lambda host=None, **kwargs: service)
    home = tmp_path / "never-made"
    one = partner(poke=True)

    def run(*words):
        code = cli.main(["--home", str(home), "ask", *words])
        return code, json.loads(capsys.readouterr().out)

    code, said = run(ask.link_of(one.key), "Hva er 2 + 2?", "--wait", "60")
    assert code == 0 and said["kind"] == "answer"
    # The model is gone from the partner's machine: the partner says so, and that is its answer, not a failure here.
    fake.models = []
    code, said = run(one.key, "Hva er 3 + 3?", "--wait", "60")
    assert code == 3 and said["kind"] == "error" and said["code"] == "no_model"
    code, said = run(Keys.generate().public, "Er det noen der?", "--wait", "2")
    assert code == 4 and said["error_code"] == "no_answer"
    code, said = run("https://example.org/", "never sent")
    assert code == 1 and said["error_code"] == "ask_failed"
    assert cli.main(["--home", str(home), "ask", one.key, "never sent", "--wait", "0"]) == 2
    # No home was opened, locked or made for any of it.
    assert not home.exists()

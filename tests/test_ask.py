"""aamio ask: one question to an open model partner, asked as a key made for it, with nothing but aamio.

The partner here is the real aamio-ollama worker with the open mode on, against the service double and a fake Ollama,
the same one the open-door tests run, so the asking side in the core is held to the bot that runs in the field.
"""

import json
import pathlib
import sys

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

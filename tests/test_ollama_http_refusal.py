"""HTTP refusals at aamio-ollama's asking command line, with the real outbox and a local service double."""

from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "programs" / "ollama" / "src"))

from aamio import addons, cli
from aamio.crypto import Keys
from aamio.runtime import Runtime
from aamio_ollama import cli as model_cli, client
from test_conversation_trace import Service


@pytest.fixture
def terminal(tmp_path, monkeypatch):
    """Separate command invocations reopen the same temporary home. Each HTTP POST has a scripted answer."""
    home = str(tmp_path / "asking")
    service = Service()
    service.opened("b" * 20)
    key = Keys.generate().public
    replies = []
    posts = []

    def runtime(**kwargs):
        rt = Runtime(home=home, host="https://fake.test", archive=False)
        rt.client = service.client()
        rt.address_for = lambda partner: ("b" * 20, key)
        post = rt.client.post

        def send(*args, **kwargs):
            posts.append(args[1])
            if not replies:
                pytest.fail("unexpected repeat of the send")
            status = replies.pop(0)
            return post(*args, **kwargs) if status == 201 else (status, {"error": "fixture"})

        rt.client.post = send
        return rt

    rt = runtime()
    rt.partner_add("model", key)
    rt.ensure_inbox()
    rt.release()
    monkeypatch.setattr(addons, "_home", None)
    monkeypatch.setattr(addons, "_cache", {})
    monkeypatch.setattr(cli, "Runtime", runtime)
    monkeypatch.setattr(model_cli, "Runtime", runtime)
    return home, replies, posts, runtime


def test_ask_says_http_403_instead_of_waiting_and_offering_to_retry(terminal, capsys):
    home, replies, posts, _ = terminal
    replies.append(403)
    code = model_cli.main(["ask", "--home", home, "model", "hello", "--wait", "0"])
    stdio = capsys.readouterr()
    assert not stdio.out and len(posts) == 1
    assert code == 2 and "HTTP 403" in stdio.err and "--id" not in stdio.err


@pytest.mark.parametrize("first", [201, 0, 502])
def test_a_later_403_stops_resends_but_an_earlier_question_may_have_arrived(terminal, first):
    _, replies, posts, runtime = terminal
    rt = runtime()
    replies.extend([first, 403])
    now = 0

    def read(wait):
        nonlocal now
        now += wait
        return []

    rt.read = read
    try:
        assert client.ask(rt, "model", "hello", clock=lambda: now, wait=15, every=5) is None
        assert now == 15 and len(posts) == 2
    finally:
        rt.release()

"""The asking CLI validates before opening a home or making a public lookup."""

import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "programs" / "ollama" / "src"))

from aamio_ollama import cli, client


@pytest.mark.parametrize("mode", [[], ["--poke"]])
@pytest.mark.parametrize("question,options", [
    ("ok", ["--id", ""]), ("ok", ["--id", "x" * 32]), (" \t", []),
    ("ok", ["--wait", "-1"]), ("ok", ["--every", "0"]),
])
def test_invalid_question_does_nothing(monkeypatch, capsys, mode, question, options):
    def forbidden(*args, **kwargs):
        pytest.fail("invalid arguments reached the home or public service")

    monkeypatch.setattr(cli, "Runtime", forbidden)
    monkeypatch.setattr(client, "poke_key", forbidden)
    monkeypatch.setattr(cli.protocol, "new_id", forbidden)
    assert cli.main(["ask", *mode, "model", question, *options]) == 2
    output = capsys.readouterr()
    assert not output.out and output.err


def test_ask_output_survives_a_windows_pipe_and_warns_about_other_mail(monkeypatch):
    pipe = io.BytesIO()
    out = io.TextIOWrapper(pipe, encoding="cp1252")
    err = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    monkeypatch.setattr(cli, "Runtime", lambda **kw: SimpleNamespace(close=lambda: None))
    reply = {"kind": "answer", "text": "Blåbær – 東京", "other_messages": 2}
    monkeypatch.setattr(client, "ask", lambda *a, **kw: reply)
    assert cli.main(["ask", "model", "Q", "--json"]) == 0
    out.flush()
    assert json.loads(pipe.getvalue().decode("utf-8")) == reply
    assert "2 other message" in err.getvalue()


def test_read_failure_after_send_preserves_the_id(monkeypatch, capsys):
    closed = []
    rt = SimpleNamespace(partner_by_name=lambda name: {"name": name, "key": "k"},
                         send=lambda *a, **kw: {"sha256": "a" * 64}, close=lambda: closed.append(True))

    def broken(**kw):
        raise RuntimeError("private inbox details")

    rt.read = broken
    monkeypatch.setattr(cli, "Runtime", lambda **kw: rt)
    rid = "c" * 32
    assert cli.main(["ask", "model", "Q", "--id", rid]) == 4
    output = capsys.readouterr()
    assert not output.out and "private inbox" not in output.err
    assert "unknown" in output.err and "--id " + rid in output.err and closed == [True]

"""HTTP refusals at aamio send and aamio outbox retry, with the real outbox and a local service double."""

import json

import pytest

from aamio import cli
from test_ollama_http_refusal import terminal  # noqa: F401  the same temporary home and scripted service


@pytest.mark.parametrize("first, outcome", [(403, "refused"), (429, "refused"), (0, "unknown"), (502, "attempted")])
def test_send_and_its_retry_do_not_exit_success_on_http_refusal(terminal, capsys, first, outcome):
    """A retry that ends without a confirmed delivery exits 1, whatever the first answer was.

    The 403 case passes on 0.7.20 as well and guards what does not change: a refusal the service will repeat is not
    retryable, and the send already exits 1. The other three fail there, where the retry exited 0.
    """
    home, replies, posts, _ = terminal
    replies.append(first)
    assert cli.main(["--home", home, "send", "model", "hello"]) == 1
    sent = json.loads(capsys.readouterr().out)
    assert sent["status"] == first and sent["outcome"] == outcome and len(posts) == 1
    if first == 403:
        assert sent["retryable"] is False
        return
    replies.append(403)
    code = cli.main(["--home", home, "outbox", "retry", "--id", sent["message_id"]])
    row, = json.loads(capsys.readouterr().out)["retried"]
    assert posts[0] == posts[1]
    assert row["http"] == 403 and row["status"] == ("refused" if first == 429 else "attempted")
    assert code == 1


def test_retry_of_a_temporary_refusal_can_still_succeed(terminal, capsys):
    """Unchanged from 0.7.20, and so it passes there too: a retry that is delivered exits 0. It guards that the new exit
    code does not make a delivered retry an error."""
    home, replies, posts, _ = terminal
    replies.extend([429, 201])
    assert cli.main(["--home", home, "send", "model", "hello"]) == 1
    capsys.readouterr()
    assert cli.main(["--home", home, "outbox", "retry"]) == 0
    row, = json.loads(capsys.readouterr().out)["retried"]
    assert row["status"] == "delivered" and posts[0] == posts[1]


def test_a_mixed_batch_reports_every_result_and_does_not_exit_success(terminal, capsys):
    home, replies, _, _ = terminal
    replies.extend([429, 429, 403, 201])
    for text in ("first", "second"):
        assert cli.main(["--home", home, "send", "model", text]) == 1
        capsys.readouterr()
    assert cli.main(["--home", home, "outbox", "retry"]) == 1
    rows = json.loads(capsys.readouterr().out)["retried"]
    assert [(row["status"], row["http"]) for row in rows] == [("refused", 403), ("delivered", 201)]

"""What the model is told about a message, a failure, and a tool.

Three things were flattened on the way out of the local MCP server, and each
one removed the distinction a reader needs to act on.

A read stripped `from_key`, so two different strangers both arrived as
"unknown key" and could not be told apart. The key is the sender's public
Ed25519 key — the same value that sits on every board post — not a secret.

A failed send was reduced to `str(error)`. The outcome, the status and the
message id are all known at that point; the id was not even in the sentence.
Refused and unknown want opposite reactions, and a model with neither the id
nor the distinction will simply send again.

Every tool said `destructiveHint: false`, closing a thread and withdrawing a
board post included, and the receipt tool called itself read-only although
`anchor` publishes to an external service. Hints are not a permission check,
but a wrong hint shown to a person is worse than no hint.
"""

import sys
import threading
from types import SimpleNamespace

sys.path.insert(0, "src")

from aamio.mcp_server import TOOLS, dispatch
from aamio import mcp_server
from aamio.runtime import Channel, Runtime, SendFailed
from signing import keypair, stored

# Three identities with real keys, since a reader verifies the signature itself.
KEYS = {"known-key": keypair(1), "stranger-one": keypair(2), "stranger-two": keypair(3)}

BY_NAME = {tool["name"]: tool for tool in TOOLS}


def runtime_holding(messages):
    runtime = object.__new__(Runtime)
    channel = Channel("inbox", "read-key", "w" * 20, 2000000000)
    runtime.channels = {"inbox": channel}
    runtime.lock = threading.RLock()
    runtime.peers = {}
    runtime.partners = [{"name": "builder", "key": KEYS["known-key"].public}]
    runtime.name_for_key = lambda key: "builder" if key == KEYS["known-key"].public else None
    runtime.save_state = lambda: None
    runtime.log = lambda text: None
    runtime.archive = lambda label, record: None
    runtime.archive_enabled = False
    runtime.client = SimpleNamespace(read=lambda *args: (200, {"messages": messages}))

    return runtime, channel


def message(seq, key, body):
    return stored("w" * 20, seq, body, KEYS[key], at=1700000000 + seq)


def test_two_strangers_are_two_identities():
    runtime, channel = runtime_holding([
        message(1, "stranger-one", "first"),
        message(2, "stranger-two", "second"),
    ])
    entries = runtime.poll(channel)[1]

    assert [e["sender"] for e in entries] == ["unknown key", "unknown key"]
    # The label is the same for both; the key is not, and the key is what a
    # reader has to be able to compare.
    assert entries[0]["from_key"] != entries[1]["from_key"]
    assert [e["known_contact"] for e in entries] == [False, False]


def test_verified_and_unknown_are_separate_facts():
    runtime, channel = runtime_holding([
        message(1, "known-key", "from a contact"),
        message(2, "stranger-one", "from a stranger"),
    ])
    entries = runtime.poll(channel)[1]

    assert entries[0]["known_contact"] is True and entries[0]["sender"] == "builder"
    assert entries[1]["known_contact"] is False
    # Both signatures verified. Verified says nothing about being known.
    assert [e["verified"] for e in entries] == [True, True]


def test_the_public_key_survives_the_read_tool():
    runtime, _ = runtime_holding([message(1, "stranger-one", "hello")])
    # The stub takes what Runtime.read takes: wait and a limit. It has had both
    # since AAM-011; only the tool could not pass the second one.
    runtime.read = lambda wait, limit=50: runtime.poll(runtime.channels["inbox"])[1]
    out = dispatch(runtime, "aamio_read", {})

    assert out["structuredContent"]["messages"][0]["from_key"] == KEYS["stranger-one"].public


def test_a_model_can_say_how_much_comes_back():
    """A thread may hold two hundred messages of 65536 bytes, and the tool took no limit.

    The runtime capped at fifty and a model could neither see that nor ask for less,
    so one read could carry more than the conversation holds.
    """
    runtime, _ = runtime_holding([message(1, "stranger-one", "hello")])
    asked = []
    runtime.read = lambda wait, limit=50: (asked.append(limit), runtime.poll(runtime.channels["inbox"])[1])[1]

    dispatch(runtime, "aamio_read", {})
    dispatch(runtime, "aamio_read", {"limit": 3})

    assert asked == [50, 3], "the limit a model asked for did not reach the runtime: %s" % asked

    tool = next(t for t in mcp_server.TOOLS if t["name"] == "aamio_read")
    assert "limit" in tool["inputSchema"]["properties"]
    assert "fifty by default" in tool["description"], "a default nobody is told is a default nobody uses"


def test_a_model_can_say_how_many_bytes_come_back():
    """Fifty small messages and fifty large ones are the same count and 3 MB apart.

    The service has answered a byte budget since 0.7.2 and the hosted tool has taken
    one since the same day. The local tool took only the count, so the surface a model
    runs on its own machine was the one that could not ask. A count is not a budget:
    the caller cannot know what fifty messages weigh before reading them.
    """
    runtime, _ = runtime_holding([message(1, "stranger-one", "hello")])
    asked = []
    runtime.read = lambda wait, limit=50, max_bytes=None: (
        asked.append((limit, max_bytes)), runtime.poll(runtime.channels["inbox"])[1])[1]

    dispatch(runtime, "aamio_read", {})
    dispatch(runtime, "aamio_read", {"max_bytes": 4096})
    dispatch(runtime, "aamio_read", {"limit": 3, "max_bytes": 4096})

    assert asked == [(50, mcp_server.DEFAULT_MAX_BYTES), (50, 4096), (3, 4096)], (
        "the byte budget a model asked for did not reach the runtime: %s" % asked)


def test_a_read_that_asks_for_no_budget_still_gets_one():
    """Fifty messages of 65536 bytes is more than the conversation can carry, and the
    tool said so itself while passing no budget at all. A caller that thought about
    it is unaffected; one that did not is no longer the one that finds out."""
    runtime, _ = runtime_holding([message(1, "stranger-one", "hello")])
    asked = []
    runtime.read = lambda wait, limit=50, max_bytes=None: (
        asked.append(max_bytes), runtime.poll(runtime.channels["inbox"])[1])[1]

    dispatch(runtime, "aamio_read", {})

    assert asked == [mcp_server.DEFAULT_MAX_BYTES], asked
    assert mcp_server.DEFAULT_MAX_BYTES >= 512, "the service refuses less than 512"


def test_a_runtime_that_does_not_take_a_budget_is_left_as_it_was():
    """The reason there was no default, kept: a wrapper or a subclass may have the
    older signature, and a default that reached it would be a TypeError in place of
    a read."""
    runtime, _ = runtime_holding([message(1, "stranger-one", "hello")])
    asked = []
    # No max_bytes at all, as an older wrapper would be.
    runtime.read = lambda wait, limit=50: (
        asked.append(limit), runtime.poll(runtime.channels["inbox"])[1])[1]

    answer = dispatch(runtime, "aamio_read", {})

    assert asked == [50], asked
    assert answer.get("isError") is not True, answer

    tool = next(t for t in mcp_server.TOOLS if t["name"] == "aamio_read")
    assert "max_bytes" in tool["inputSchema"]["properties"], (
        "the service takes a byte budget and the local tool does not offer one")


def test_a_budget_too_small_to_be_answered_is_refused_rather_than_guessed_at():
    """512 is the floor because one message can be 65536 bytes.

    Under the floor there is nothing sensible to do: a signed message cannot be cut in
    half and still verify, so a tiny budget either returns nothing forever or returns
    one whole message over budget. The refusal says which, so the model sets a real one.
    """
    runtime, _ = runtime_holding([message(1, "stranger-one", "hello")])
    reached = []
    runtime.read = lambda wait, limit=50, max_bytes=None: (
        reached.append(max_bytes), runtime.poll(runtime.channels["inbox"])[1])[1]

    for bad in (0, -1, 100, "4096", True):
        answer = dispatch(runtime, "aamio_read", {"max_bytes": bad})
        assert answer["isError"] is True, "max_bytes=%r was accepted" % (bad,)
        assert "512" in answer["structuredContent"]["error"], answer["structuredContent"]
        assert "too_large" in answer["structuredContent"]["fix"], (
            "the fix does not say what happens to a message over budget")

    assert reached == [], "a refused budget still reached the runtime: %s" % reached


def refused_send(outcome):
    runtime = SimpleNamespace(send=lambda *a, **k: (_ for _ in ()).throw(
        SendFailed(outcome, "m-acac9b3fbdf77d8e", 413 if outcome == "refused" else 0, "detail")
    ))

    return dispatch(runtime, "aamio_send", {"to": "builder", "text": "hello"})["structuredContent"]


def test_a_refused_send_says_so_and_says_not_to_repeat_it():
    out = refused_send("refused")

    assert out["error_code"] == "send_refused"
    assert out["outcome"] == "refused"
    assert out["status"] == 413
    # The same request will be refused again; that is a definite no.
    assert out["retryable"] is False
    assert out["message_id"] == "m-acac9b3fbdf77d8e"


def test_an_unknown_outcome_is_not_reported_as_a_failure():
    out = refused_send("unknown")

    assert out["error_code"] == "send_unknown"
    assert out["outcome"] == "unknown"
    # Not False: whether to send again cannot be decided from this alone.
    assert out["retryable"] is None
    assert out["message_id"] == "m-acac9b3fbdf77d8e"
    assert "aamio_pending" in out["fix"]
    assert "message_id" in out["fix"]


def test_the_message_id_is_reachable_and_not_only_in_prose():
    for outcome in ("refused", "unknown"):
        out = refused_send(outcome)
        assert out["message_id"], outcome


def test_taking_something_away_is_marked_as_taking_something_away():
    for name in ("aamio_close_channel", "aamio_board_withdraw"):
        hints = BY_NAME[name]["annotations"]
        assert hints["destructiveHint"] is True, name
        assert hints["readOnlyHint"] is False, name


def test_a_tool_that_can_publish_externally_is_not_read_only():
    hints = BY_NAME["aamio_receipt"]["annotations"]

    assert hints["readOnlyHint"] is False
    assert hints["idempotentHint"] is False
    assert "anchor" in BY_NAME["aamio_receipt"]["description"]


def test_reading_and_looking_up_stay_read_only():
    for name in ("aamio_read", "aamio_whoami", "aamio_partners", "aamio_channels"):
        assert BY_NAME[name]["annotations"]["readOnlyHint"] is True, name
        assert BY_NAME[name]["annotations"]["destructiveHint"] is False, name


def test_the_receipt_tool_says_the_channel_is_a_local_label():
    description = BY_NAME["aamio_receipt"]["description"]

    # The default is inbox, which is rarely the channel a board answer is on.
    assert "local channel label" in description
    assert "aamio_channels" in description


# --------------------------------------------------------------------------
# The advice on a failed send, driven through the real send -> _deliver ->
# dispatch path rather than a hand-built exception, because the classification
# that was wrong lives in _deliver and a constructed SendFailed would skip it.


def sending_runtime(status, home):
    """A runtime whose only fiction is the HTTP layer. Nothing writes: the
    outbox, the archive and the state are all stubbed, so there is no home."""
    from aamio.crypto import Keys

    runtime = object.__new__(Runtime)
    runtime.home = home
    runtime.host = "https://aamio.test"
    runtime.lock = threading.RLock()
    runtime.keys = Keys.generate()
    runtime.partners = []
    runtime.peers = {}
    runtime.outbox = {}
    runtime.tags = []
    runtime.archive_enabled = False
    runtime.archive = lambda label, record: None
    runtime.save_outbox = lambda: None
    runtime.save_state = lambda: None
    runtime.log = lambda text: None
    runtime.name_for_key = lambda key: None
    runtime.presence_at = 9e18
    inbox = Channel("inbox", "read-key", "i" * 20, 9e18)
    runtime.channels = {"inbox": inbox}
    runtime.ensure_inbox = lambda: inbox

    recipient = Keys.generate()
    address = "w" * 20
    runtime.peers[address] = recipient.public
    runtime.client = SimpleNamespace(
        post=lambda w, envelope, key, signature, *rest, **more: (status, {"error": "as the server said"} if status else None)
    )

    return runtime, address


def send_through(status):
    runtime, address = sending_runtime(status, "unused")

    return dispatch(runtime, "aamio_send", {"to": address, "text": "hello"})["structuredContent"]


def test_a_rate_window_is_not_a_reason_to_change_the_message():
    out = send_through(429)

    assert out["outcome"] == "refused"
    assert out["status"] == 429
    # The message is fine. Saying "change the request" here contradicts the
    # client's own outbox_retry, which will happily resend these bytes.
    assert out["retryable"] is True
    assert "not because of the message" in out["fix"]
    assert "Do not change the content" in out["fix"]


def test_a_message_too_large_will_not_get_smaller_by_repeating():
    out = send_through(413)

    assert out["retryable"] is False
    assert "will refuse the same bytes again" in out["fix"]


def test_no_answer_keeps_the_uncertainty_and_the_id():
    out = send_through(0)

    assert out["outcome"] == "unknown"
    assert out["retryable"] is None
    assert out["message_id"]
    # Two things the advice must not tell a model to do from here: read the
    # recipient's thread, which needs their read key, and retry by id through
    # aamio_send, which takes no id. Until 20 September there was no retry tool
    # at all and the advice said so; now it names the one that does the job,
    # and the rule against composing a replacement is unchanged.
    assert "not yours to read" in out["fix"]
    assert "aamio_outbox_retry" in out["fix"]
    assert "do not compose a replacement" in out["fix"]
    assert "no retry-by-id tool" not in out["fix"]


def test_a_server_error_is_left_undecided_rather_than_guessed():
    out = send_through(500)

    # It answered, so it is not "unknown" in the no-reply sense; but whether it
    # stored the message before failing is not something this side knows.
    assert out["retryable"] is None
    assert "unsettled" in out["fix"]


def test_the_advice_and_the_retry_mechanism_cannot_disagree():
    """Both halves, by using both.

    This used to read send_advice and then write in a comment that outbox_retry skips
    exactly the same list. The comment was the only thing holding the second half, so
    when retry changed its filter a 429 came back retryable: true, do not change the
    content -- and retry refused to send those same bytes. A review, 20 September 2026.
    """
    from aamio.runtime import SEND_DETERMINISTIC, SEND_TRY_LATER, outbox_retryable, send_advice

    for status in SEND_DETERMINISTIC:
        assert send_advice("refused", status)[0] is False, status
        assert not outbox_retryable(
            {"id": "m", "status": "refused", "last_status": status, "attempts": 1}), status

    for status in SEND_TRY_LATER:
        assert send_advice("refused", status)[0] is True, status
        assert outbox_retryable(
            {"id": "m", "status": "refused", "last_status": status, "attempts": 1}), (
            "%d is advised as worth sending again and retry will not send it" % status)

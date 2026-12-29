"""A message to an inbox that has closed is not sent, and the sender is told so.

A write to an address nobody has open makes a new inbox there, with its own
lifetime and no list, and the service answers it 201. So a message to an inbox
its owner had closed, or that had expired more than about a minute before, was
told as delivered, while it lay in a thread nobody reads. aisense found it in
the browser extension on 28 December 2026, and it was the same in this client,
in the Node client, in aamio-php and in aamio-cli.

Now the gate is asked before each message whether the inbox is there. When the
service says it is gone, the send ends as it does when the service refuses the
write with 410: nothing is posted, nothing is left open, and what is said next
is what can be done. Only two answers count as gone: 410, and 404 that names
the address. Anything else says nothing about the inbox, and the message goes
as before.

An inbox can also close between the answer of its gate and the message, and its
owner can open another at the same address. So the message says which inbox it
is for, the one whose gate was read, and the service judges that where it stores
the message, from version 0.7.109. It says an inbox that is open where the gate
named none.
"""

import json
import os
import shutil
import sys
import threading
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, "src")
sys.path.insert(0, "tests")

import test_conversation_trace as trace_fixture
from aamio import cli, mcp_server
from aamio.client import AamioClient, GateAnswer
from aamio.crypto import Keys, thread_signing_input
from aamio.gate import GateStop
from aamio.runtime import SendFailed, outbox_outcome, send_advice
from test_check_2026_11_12 import Board, partners, world  # noqa: F401  world is a fixture
from test_conversation_trace import HOMES, answer_with, direct, pair, runtime_for
from test_pairing import kept, taken, to_the_code
from test_poke_contact import Pair

GONE = "The inbox has closed or expired."
NOT_THERE = {"error": "No thread", "fix": "Nobody has opened a thread at this address."}


def teardown_module(module):
    for home in HOMES:
        shutil.rmtree(home, ignore_errors=True)


class Watched:
    """What a runtime asks the service for: every gate it reads and every message it posts, in the order they come."""

    def __init__(self, runtime):
        self.calls = []
        self.gate, self.post = runtime.client.gate_timed, runtime.client.post
        runtime.client.gate_timed, runtime.client.post = self.read_gate, self.write

    def read_gate(self, w):
        self.calls.append(("gate", w))
        return self.gate(w)

    def write(self, w, *given, **more):
        self.calls.append(("post", w))
        return self.post(w, *given, **more)

    def posts(self):
        return [w for what, w in self.calls if what == "post"]

    def gates(self):
        return [w for what, w in self.calls if what == "gate"]


def closed(service, w):
    """The inbox at w as it is once its owner has closed it: the service has nothing there."""
    del service.threads[w]


def another(service, w):
    """A new inbox at the same address, which whoever holds the read key can open once the first is closed, also in the same second."""
    closed(service, w)
    service.opened(w)


def expired(service, w):
    """The inbox at w in the minute after its time ran out: the service still knows it, and takes no more writes."""
    service.threads[w]["expire_at"] = service.time() - 1


def refused(call, *given, **more):
    with pytest.raises(SendFailed) as failed:
        call(*given, **more)
    error = failed.value
    assert (error.outcome, error.status) == ("refused", 410)
    return error


# -------------------------------------------------------------- an address --

@pytest.mark.parametrize("ended", [closed, expired])
def test_a_message_to_an_inbox_that_is_gone_is_not_sent_and_says_so(ended):
    service, a, b = pair()
    w = b.channels["inbox"].w
    ended(service, w)
    seen = Watched(a)

    error = refused(a.send, w, "an answer to a closed inbox", None)

    assert seen.posts() == [] and GONE in str(error) and "open one" not in str(error)
    assert not service.threads.get(w, {}).get("messages"), "nothing was put at the address"
    [entry] = a.outbox.values()
    assert (entry["status"], entry["last_status"], outbox_outcome(entry)) == ("refused", 410, "refused") and not entry.get("posting")
    assert a.outbox_pending() == [] and a.outbox_retry(entry["id"]) == [], "it is settled, and there is nothing to send again"


def test_the_gate_is_asked_before_every_message_and_not_once_for_an_address():
    # The case from the field: the first message went, the owner closed the inbox, and the second was told as delivered
    # on the word of a gate read before that.
    service, a, b = pair()
    w = b.channels["inbox"].w
    seen = Watched(a)
    assert a.send(w, "the first", None)["seq"] == 1
    assert seen.calls == [("gate", w), ("post", w)], "one read of the gate for one message"
    closed(service, w)

    refused(a.send, w, "the second", None)

    assert seen.posts() == [w] and w not in service.threads


@pytest.mark.parametrize("answer", [
    (0, {"error": "no answer"}), (429, {"error": "too many reads"}), (500, {"error": "boom"}), (503, None),
    (404, {"error": "Not found"}), (404, dict(NOT_THERE, w="b" * 20)), (404, None), (404, "<html>"), (404, []), (200, "text"),
])
def test_an_answer_that_does_not_say_the_inbox_is_gone_stops_nothing(answer):
    service, a, b = pair()
    w = b.channels["inbox"].w
    a.client.gate_timed = lambda w: (answer[0], answer[1], None)

    assert a.send(w, "goes as before", None)["seq"] == 1
    assert len(service.threads[w]["messages"]) == 1


def test_a_gate_that_could_not_be_read_this_time_leaves_what_was_read_before():
    # A gate never changes while its inbox lives, so what an earlier read found is still the best there is to go on.
    service, a, b = pair()
    w = b.channels["inbox"].w
    asks = {"advise": {"pow": {"bits": 4, "covers": 1}}}
    answers = [(200, asks, 600), (429, {"error": "too many reads"}, None), (429, {"error": "too many reads"}, None)]
    a.client.gate_timed = lambda w: answers.pop(0) if len(answers) > 1 else answers[0]
    works = []
    post = a.client.post

    def written(w, body, key, signature, content_type="text/plain", work=None, expect=None):
        works.append(work)
        return post(w, body, key, signature, content_type, work, expect)

    a.client.post = written
    a._gate_for(w)

    a.send(w, "with the work it asked for", None)

    assert len(works) == 1 and works[0] is not None


# ------------------------------------- closed between the gate and the message --

def closing_after_its_gate(runtime, service, w, end=closed, then=None, look=1):
    """The inbox at w is open when its gate is asked, for the first time or as the look given says, and ends right after."""
    real = runtime.client.gate_timed
    looks = []

    def gate_timed(at):
        answer = real(at)
        if at == w:
            looks.append(at)
            if len(looks) == look:
                end(service, w)
                if then is not None:
                    then()
        return answer

    runtime.client.gate_timed = gate_timed


def from_an_older_client(service, runtime, w):
    """A message with no condition, as clients before 0.7.28 write: where no inbox is, it opens a thread of its own."""
    body = "from a client that asks for nothing"
    status, _ = runtime.client.post(w, body, runtime.keys.public, runtime.keys.sign(thread_signing_input(w, body)))
    assert status == 201 and service.threads[w]["by_a_message"] is True


def test_an_inbox_that_closes_between_its_gate_and_the_message_gets_nothing():
    service, a, b = pair()
    w = b.channels["inbox"].w
    closing_after_its_gate(a, service, w)
    seen = Watched(a)

    error = refused(a.send, w, "it was open a moment ago", None)

    assert seen.calls == [("gate", w), ("post", w)] and w not in service.threads and GONE in str(error)
    [entry] = a.outbox.values()
    assert (entry["status"], entry["last_status"], outbox_outcome(entry)) == ("refused", 410, "refused")
    assert a.outbox_pending() == [] and a.outbox_retry(entry["id"]) == [], "it is settled, and there is nothing to send again"
    assert a.outbox_forget(entry["id"])["note"] == "the inbox at that address has closed or expired, so it was not stored, and nothing will be sent now"


def test_a_thread_an_older_client_opened_at_the_address_is_not_taken_for_the_inbox():
    # Both ways: opened in the moment between the gate and the message, and standing there when the gate is asked.
    service, a, b = pair()
    w = b.channels["inbox"].w
    real = a.client.post
    closing_after_its_gate(a, service, w, then=lambda: from_an_older_client(service, SimpleNamespace(client=SimpleNamespace(post=real), keys=b.keys), w))
    seen = Watched(a)

    refused(a.send, w, "to the owner", None)
    refused(a.send, w, "and once more", None)

    assert seen.calls == [("gate", w), ("post", w), ("gate", w)] and len(service.threads[w]["messages"]) == 1


def test_a_thread_its_owner_reads_is_an_inbox_whoever_opened_it():
    # The service lost the inbox, a message opened a thread at its address, and the owner reads on there.
    service, a, b = pair()
    w = b.channels["inbox"].w
    closed(service, w)
    from_an_older_client(service, a, w)
    b.poll(b.channels["inbox"], 0)

    assert a.send(w, "what is written here is read", None)["seq"] == 2


def test_a_service_that_does_not_judge_it_takes_the_message_as_before():
    # Its gate is then all there is to ask, as it was before 0.7.28.
    service, a, b = pair()
    service.judges = False
    w = b.channels["inbox"].w
    closing_after_its_gate(a, service, w)

    assert a.send(w, "to a service from before", None)["seq"] == 1 and w in service.threads
    assert ["instance" in entry for entry in a.outbox.values()] == [False], "its gate named none"


def test_a_message_that_may_have_arrived_stays_open_when_the_service_finds_the_inbox_closed():
    service, a, b = pair()
    w = b.channels["inbox"].w
    real = answer_with(a, 0, stored=False)
    with pytest.raises(SendFailed) as failed:
        a.send(w, "no answer to this one", None)
    a.client.post = real
    message = failed.value.message_id
    closing_after_its_gate(a, service, w)

    [row] = a.outbox_retry(message)

    assert (row["status"], row["http"]) == ("attempted", 410) and w not in service.threads
    assert [one["id"] for one in a.outbox_pending()] == [message], "nothing here says that the first attempt never landed"


@pytest.mark.parametrize("said", [None, "<html>", {"error": "Precondition Failed"}, {"error": "No inbox is open at this address", "w": "b" * 20}])
def test_a_412_that_does_not_name_the_address_is_not_taken_for_a_closed_inbox(said):
    # As from something in front of the service, which knows nothing about inboxes. What became of the message is then not
    # known, and it stays open.
    service, a, b = pair()
    w = b.channels["inbox"].w
    a.client.post = lambda *given, **more: (412, said)

    with pytest.raises(SendFailed) as failed:
        a.send(w, "hello", None)

    assert (failed.value.outcome, failed.value.status) == ("attempted", 412) and GONE not in str(failed.value)
    assert [one["id"] for one in a.outbox_pending()] == [failed.value.message_id]


def expects(runtime):
    """What each message of this runtime says has to be at the address, in the order they go."""
    said = []
    real = runtime.client.post

    def post(*given, **more):
        said.append(more.get("expect"))
        return real(*given, **more)

    runtime.client.post = post
    return said


def test_every_message_of_the_runtime_says_which_inbox_it_is_for():
    service, a, b = pair()
    w = b.channels["inbox"].w
    said = expects(a)
    a.send(w, "plain", None)
    asking(a, 4)
    a.send(w, "with its work", None)
    # The gate could not be read, or named no thread: then it is an inbox that is open.
    a.client.gate_timed = lambda w: (503, None, None)
    a.send(w, "after a gate that said nothing", None)

    assert said == [service.threads[w]["instance"]] * 2 + ["open"]


# --------------------------------------- another inbox at the same address --

def test_an_inbox_opened_again_at_the_same_address_is_another_inbox():
    service, a, b = pair()
    w = b.channels["inbox"].w
    first = service.threads[w]["instance"]
    closing_after_its_gate(a, service, w, end=another)
    seen, said = Watched(a), expects(a)

    error = refused(a.send, w, "for the inbox that was there", None)

    assert seen.calls == [("gate", w), ("post", w)] and said == [first] and GONE in str(error)
    assert service.threads[w]["messages"] == [] and service.threads[w]["instance"] != first
    [entry] = a.outbox.values()
    assert (entry["instance"], entry["status"], entry["last_status"]) == (first, "refused", 410) and a.outbox_pending() == []
    assert a.send(w, "a new message is for the one that is there now", None)["seq"] == 1


@pytest.mark.parametrize("look, posts", [(1, 0), (2, 1)])
def test_an_inbox_replaced_around_the_work_gets_nothing(look, posts):
    # Before the work, so the second look finds another, and after that look, so the service does.
    service, a, b = pair()
    w = b.channels["inbox"].w
    first = service.threads[w]["instance"]
    asking(a, 4)
    closing_after_its_gate(a, service, w, end=another, look=look)
    seen, said = Watched(a), expects(a)

    refused(a.send, w, "after its work", None)

    assert len(seen.gates()) == 2 and said == [first] * posts and service.threads[w]["messages"] == []


@pytest.mark.parametrize("when", ["never", "during the work", "after it"])
def test_a_428_is_answered_in_the_same_inbox_or_not_at_all(monkeypatch, when):
    from aamio import runtime as module
    service, a, b = pair()
    w = b.channels["inbox"].w
    first = service.threads[w]["instance"]
    said = []
    real = a.client.post

    def post(at, body, key, signature, content_type="text/plain", work=None, expect=None):
        said.append((work, expect))
        if work is None:
            return 428, {"error": "This inbox requires proof of work of 4 bits", "gate": {"require": {"pow": {"bits": 4, "covers": 1}}}, "seconds_left": 500}
        return real(at, body, key, signature, content_type, work, expect=expect)

    def solve(*given):
        if when == "during the work":
            another(service, w)
        return "a-nonce"

    a.client.post = post
    monkeypatch.setattr(module, "gate_solve", solve)
    if when == "after it":
        closing_after_its_gate(a, service, w, end=another, look=2)

    if when == "never":
        assert a.send(w, "with its work", None)["seq"] == 1
    else:
        refused(a.send, w, "with its work", None)

    assert said == [(None, first)] + ([] if when == "during the work" else [("a-nonce", first)])
    assert len(service.threads[w]["messages"]) == (1 if when == "never" else 0)


def unanswered(runtime, w, stored=False):
    """A message whose answer never came: its id, with the service answering again afterwards."""
    real = answer_with(runtime, 0, stored)
    with pytest.raises(SendFailed) as failed:
        runtime.send(w, "no answer to this one", None)
    runtime.client.post = real
    return failed.value.message_id


@pytest.mark.parametrize("stored", [False, True])
def test_a_message_sent_again_after_a_restart_is_for_the_inbox_it_was_written_to(stored):
    # The one an uncertain message could do harm in: an answer meant for a question in the first inbox arrives in the next.
    service, a, b = pair()
    w = b.channels["inbox"].w
    first = service.threads[w]["instance"]
    message = unanswered(a, w, stored)
    a.close()
    again = runtime_for(service, "a", home=a.home)
    assert again.outbox[message]["instance"] == first
    another(service, w)
    seen = Watched(again)

    [row] = again.outbox_retry(message)

    assert (row["status"], row["http"]) == ("attempted", 410) and seen.posts() == [] and service.threads[w]["messages"] == []
    assert again.outbox[message]["instance"] == first and [one["id"] for one in again.outbox_pending()] == [message]


def test_a_message_sent_again_to_the_same_inbox_arrives_there():
    service, a, b = pair()
    w = b.channels["inbox"].w
    message = unanswered(a, w)
    said = expects(a)

    [row] = a.outbox_retry(message)

    assert row["status"] == "delivered" and said == [service.threads[w]["instance"]] == [a.outbox[message]["instance"]]


@pytest.mark.parametrize("kept", [None, "", "a" * 17, "a" * 16 + "\n", "A" * 16, "open", 7, ["a" * 16]])
def test_an_entry_that_names_no_inbox_is_for_the_one_it_finds(kept):
    # As an older version wrote it, or as something that is not an instance.
    service, a, b = pair()
    w = b.channels["inbox"].w
    message = unanswered(a, w)
    entry = a.outbox[message]
    del entry["instance"]
    if kept is not None:
        entry["instance"] = kept
    said = expects(a)

    [row] = a.outbox_retry(message)

    assert row["status"] == "delivered" and said == [service.threads[w]["instance"]] == [entry["instance"]]


def test_the_disk_says_which_inbox_a_message_is_for_before_it_leaves():
    service, a, b = pair()
    w = b.channels["inbox"].w
    real = a.client.post
    kept = []

    def post(*given, **more):
        with open(os.path.join(a.home, "outbox.json"), encoding="utf-8") as handle:
            kept.extend(entry.get("instance") for entry in json.load(handle).values())
        return real(*given, **more)

    a.client.post = post
    a.send(w, "hello", None)

    assert kept == [service.threads[w]["instance"]]


def test_a_partner_with_a_new_inbox_at_the_same_address_gets_the_message_there():
    # A name is for whoever it names, wherever they are now. An address is for the inbox that was there.
    service, a, b = pair()
    w = b.channels["inbox"].w
    first = service.threads[w]["instance"]
    online(b)
    closing_after_its_gate(a, service, w, end=another)
    said = expects(a)

    sent = a.send("b", "hello", None)

    second = service.threads[w]["instance"]
    assert (sent["w"], sent["seq"], said) == (w, 1, [first, second]) and first != second
    one, two = a.outbox.values()
    assert (one["status"], one["last_status"], two["status"], two["replaces"]) == ("refused", 410, "delivered", one["id"])


@pytest.mark.parametrize("said, instance", [
    ("a" * 16, "a" * 16), (" " + "b" * 16 + " ", "b" * 16), (None, None), ("", None), ("a" * 15, None), ("a" * 17, None), ("A" * 16, None),
    ("a" * 16 + ", " + "b" * 16, None), ("open", None), ("a" * 15 + "1", None),
])
def test_the_gate_names_its_inbox_in_a_header(said, instance):
    client = AamioClient("https://aamio.test")
    headers = {"x-seconds-left": "90"}
    if said is not None:
        headers["x-instance"] = said
    client.http = lambda method, url, body=None, headers_sent=None, timeout=None, with_headers=False: (200, {}, headers)
    answer = client.gate_timed("q" * 20)

    assert answer == (200, {}, 90) and answer.instance == instance


def test_an_inbox_that_is_gone_names_none():
    client = AamioClient("https://aamio.test")
    client.http = lambda method, url, body=None, headers_sent=None, timeout=None, with_headers=False: (404, {"w": "q" * 20}, {"x-instance": "a" * 16})

    assert client.gate_timed("q" * 20).instance is None


def test_the_client_sends_the_condition_as_a_header_and_only_when_it_is_asked_to():
    client = AamioClient("https://aamio.test")
    sent = []
    client.call = lambda method, path, body=None, headers=None, **more: sent.append(headers) or (201, {})
    client.post("q" * 20, "x", "key", "sig")
    client.post("q" * 20, "x", "key", "sig", expect="open")
    client.post("q" * 20, "x", "key", "sig", work="7", expect="a" * 16)

    assert ["X-Expect" in headers for headers in sent] == [False, True, True] and [headers.get("X-Expect") for headers in sent[1:]] == ["open", "a" * 16]
    assert sent[2]["X-Work"] == "7"


# --------------------------------------------------------------- a partner --

def online(runtime, w=None):
    runtime.client.service.presence[runtime.keys.public] = w or runtime.channels["inbox"].w


def test_a_partner_who_has_a_new_inbox_gets_the_message_there():
    service, a, b = pair()
    old = b.channels["inbox"].w
    online(b)
    lookups = []
    look = a.client.presence_lookup

    def looked(prefixes, wait=0):
        lookups.append(1)
        found = look(prefixes, wait)
        # The partner opens a new inbox right after the first answer, which still named the old one.
        if len(lookups) == 1:
            closed(service, old)
            online(b, b.client.open_thread(600)[3])
        return found

    a.client.presence_lookup = looked
    seen = Watched(a)

    sent = a.send("b", "hello", None)

    assert sent["w"] != old and seen.posts() == [sent["w"]] and old not in service.threads
    first, second = a.outbox.values()
    assert (first["status"], first["last_status"], second["status"], second["replaces"]) == ("refused", 410, "delivered", first["id"])


def test_a_partner_whose_presence_still_names_the_closed_inbox_gets_nothing_and_the_sender_hears_it():
    service, a, b = pair()
    w = b.channels["inbox"].w
    online(b)
    closed(service, w)
    seen = Watched(a)

    refused(a.send, "b", "hello", None)

    assert seen.posts() == [] and w not in service.threads and a.outbox_pending() == []


# ------------------------------------------------------- what is said of it --

def test_the_advice_says_the_inbox_is_gone_and_what_to_do():
    retryable, fix = send_advice("refused", 410)

    assert retryable is False
    assert fix == ("The inbox at that address has closed or expired, or was never opened, so the message was not delivered and will not be. Send it as a new message: "
                   "to the partner by name once they are online, or to a new address from the owner. There is nothing to retry.")
    # An earlier attempt may have arrived, so what is said of that one stays.
    assert send_advice("attempted", 410) != (retryable, fix) and send_advice("refused", 403)[1] != fix


def test_the_command_line_and_mcp_say_the_same(capsys):
    service, a, b = pair()
    w = b.channels["inbox"].w
    closed(service, w)
    fix = send_advice("refused", 410)[1]

    code = cli.run(SimpleNamespace(command="send", to=w, text="hello", data=None), a)
    said = json.loads(capsys.readouterr().out)
    assert code == 1 and (said["error_code"], said["outcome"], said["status"], said["retryable"], said["fix"]) == ("send_refused", "refused", 410, False, fix)
    assert GONE in said["error"]

    answer = mcp_server.dispatch(a, "aamio_send", {"to": w, "text": "hello again"})
    told = answer["structuredContent"]
    assert answer["isError"] is True and (told["error_code"], told["outcome"], told["status"], told["retryable"], told["fix"]) == ("send_refused", "refused", 410, False, fix)
    assert w not in service.threads


def test_a_message_dropped_after_its_inbox_was_gone_is_not_said_to_have_left():
    service, a, b = pair()
    w = b.channels["inbox"].w
    closed(service, w)
    error = refused(a.send, w, "hello", None)

    said = a.outbox_forget(error.message_id)

    assert said["outcome"] == "refused" and said["note"] == "the inbox at that address has closed or expired, so it was not stored, and nothing will be sent now"


# -------------------------------------------------------------- the outbox --

def test_a_message_that_may_have_arrived_stays_open_when_its_inbox_is_gone():
    service, a, b = pair()
    w = b.channels["inbox"].w
    real = answer_with(a, 0, stored=False)
    with pytest.raises(SendFailed) as failed:
        a.send(w, "no answer to this one", None)
    a.client.post = real
    message = failed.value.message_id
    closed(service, w)
    seen = Watched(a)

    [row] = a.outbox_retry(message)

    assert (row["status"], row["http"]) == ("attempted", 410) and seen.posts() == [] and w not in service.threads
    assert [one["id"] for one in a.outbox_pending()] == [message], "nothing here says that the first attempt never landed"


def test_a_message_held_back_by_a_rate_window_is_settled_when_its_inbox_is_gone():
    service, a, b = pair()
    w = b.channels["inbox"].w
    real = answer_with(a, 429, stored=False)
    with pytest.raises(SendFailed) as failed:
        a.send(w, "too many at once", None)
    a.client.post = real
    closed(service, w)
    seen = Watched(a)

    [row] = a.outbox_retry(failed.value.message_id)

    assert (row["status"], row["http"]) == ("refused", 410) and seen.posts() == [] and a.outbox_retry(failed.value.message_id) == []


# ------------------------------------------------------- proof of work first --

def asking(runtime, bits):
    """The service as it answers for an inbox that asks for work, as long as the inbox is there."""
    real = runtime.client.gate_timed

    def gate_timed(w):
        answer = real(w)
        if answer[0] != 200:
            return answer
        asked = GateAnswer((200, {"require": {"pow": {"bits": bits, "covers": 1}}}, answer[2]))
        asked.instance = answer.instance
        return asked

    runtime.client.gate_timed = gate_timed


def closing_during_the_work(monkeypatch, service, w):
    from aamio import runtime as module

    def solve(at, key, body, bits, deadline=None):
        closed(service, w)
        return "a-nonce"

    monkeypatch.setattr(module, "gate_solve", solve)


def test_an_inbox_that_closed_while_the_work_was_done_gets_nothing(monkeypatch):
    service, a, b = pair()
    w = b.channels["inbox"].w
    asking(a, 8)
    seen = Watched(a)
    closing_during_the_work(monkeypatch, service, w)

    refused(a.send, w, "after its work", None)

    assert seen.calls == [("gate", w), ("gate", w)] and w not in service.threads


def test_work_done_in_the_background_for_an_inbox_that_closed_is_told_on_the_next_read(monkeypatch):
    service, a, b = pair()
    w = b.channels["inbox"].w
    asking(a, 17)
    seen = Watched(a)
    closing_during_the_work(monkeypatch, service, w)
    a.work_budget = 0.000001

    working = a.send(w, "after its work", None)

    assert working["status"] == "working"
    deadline = time.time() + 10
    while time.time() < deadline and a.outbox[working["message_id"]]["status"] != "refused":
        time.sleep(0.02)
    told = []
    while time.time() < deadline and not told:
        told = [one for one in a.attention_taken() if one["channel"] == "send %s" % working["message_id"]]
        time.sleep(0.02)
    assert [one["state"] for one in told] == ["refused"] and "http 410" in told[0]["what"]
    assert seen.posts() == [] and w not in service.threads


def test_a_message_with_work_asks_once_before_the_work_and_once_after():
    service, a, b = pair()
    w = b.channels["inbox"].w
    asking(a, 4)
    seen = Watched(a)

    a.send(w, "with its work", None)

    assert seen.calls == [("gate", w), ("gate", w), ("post", w)]


# -------------------------------------------------- readable, board, handover --

def test_a_readable_message_to_an_inbox_that_is_gone_is_not_sent():
    service = trace_fixture.Service()
    runtime = runtime_for(service, "writer")
    seen = Watched(runtime)

    refused(runtime.send, "q" * 20, "to an owner who holds no key", readable=True)

    assert seen.posts() == [] and "q" * 20 not in service.threads


def test_an_answer_to_a_post_whose_inbox_is_gone_is_refused(world):  # noqa: F811
    service, runtime, base = world
    a, b = partners(runtime)
    a.board_post("need", "a quote", "within the hour", None, 600)
    [post] = service.posts.values()
    closed(service, post["w"])
    seen = Watched(b)

    refused(b.board_answer, post, "here is one")

    assert seen.posts() == [] and post["w"] not in service.threads


def test_a_channel_is_not_opened_for_an_address_that_is_gone(world, capsys):  # noqa: F811
    service, runtime, base = world
    a, b = partners(runtime)
    w = b.channels["inbox"].w
    a.peers[w] = b.keys.public
    closed(service, w)
    threads, labels = sorted(service.threads), sorted(a.channels)
    seen = Watched(a)

    with pytest.raises(GateStop) as stop:
        a.open_channel_with(b.keys.public, 600, None, w)

    assert stop.value.reason.startswith("the inbox at %s has closed or expired, so no channel was opened" % w)
    assert stop.value.fix == "Ask its owner for a new address, or hand the channel over to the partner by name once they are online."
    assert (sorted(service.threads), sorted(a.channels)) == (threads, labels) and seen.posts() == []
    assert cli.gate_stopped(stop.value) == 1
    said = json.loads(capsys.readouterr().out)
    assert said["error_code"] == "gate" and "opened" not in said and said["fix"] == stop.value.fix


@pytest.mark.parametrize("ended", [closed, another])
def test_a_channel_opened_just_before_the_other_inbox_closed_says_nobody_has_its_address(world, capsys, ended):  # noqa: F811
    service, runtime, base = world
    a, b = partners(runtime)
    w = b.channels["inbox"].w
    a.peers[w] = b.keys.public
    real = a.client.open_thread

    def opened(*given, **more):
        ended(service, w)
        return real(*given, **more)

    a.client.open_thread = opened
    error = refused(a.open_channel, "tender", 600, None, None, w)
    a.client.open_thread = real

    assert error.opened["label"] == "tender" and not service.threads.get(w, {}).get("messages")
    assert cli.send_failed(error, "board_channel") == 1
    said = json.loads(capsys.readouterr().out)
    assert "nobody has been given its address. Close it with `aamio channel close tender`" in said["fix"]


# ------------------------------------------------------------- first contact --

def test_the_first_answer_to_a_poke_whose_inbox_is_gone_is_not_sent_and_makes_no_contact():
    two = Pair("open")
    post_id, sent = two.invited()
    closed(two.service, sent["inbox"])

    answer = two.receiver.poke_answer(post_id, "Hei! Skriv gjerne her.")

    assert answer["outcome"] == "refused"
    assert answer["note"] == "The sender's inbox has closed or expired, so it was not stored there. This poke keeps its first answer as it was."
    assert two.service.bodies_at(sent["inbox"]) == [] and sent["inbox"] not in two.service.threads
    assert two.receiver.poke_list()["contacts"] == []
    again = two.receiver.poke_answer(post_id, "Hei! Skriv gjerne her.")
    assert (again["outcome"], again["reused"], again["message_id"]) == ("refused", True, answer["message_id"])


def test_a_step_of_a_pairing_to_an_inbox_that_is_gone_ends_the_pairing_as_unreachable():
    two, clock, post_id, code = to_the_code()
    a, b = two.sender, two.receiver
    a.poke_pair(post_id, code=code, name="kari")
    assert taken(b) == ["heard_yes"]
    w = kept_address(b, post_id)
    closed(two.service, w)
    before = len(two.service.stored)

    refused(b.poke_pair, post_id, code=code, name="ola")

    assert len(two.service.stored) == before and w not in two.service.threads
    assert b.poke_pair(post_id)["note"].startswith("A step from this side could not be delivered: the other side's reply address refused it")
    assert (kept(b, post_id)["state"], kept(b, post_id)["why"]) == ("over", "unreachable") and b.partner_list() == []


def kept_address(runtime, post_id):
    """Where the steps of a pairing go: the reply address of the contact."""
    return runtime._contact_record(post_id)["w"]


# --------------------------------------------------- a send from two threads --

def test_two_messages_at_once_to_an_inbox_that_is_gone_are_both_refused():
    service, a, b = pair()
    w = b.channels["inbox"].w
    closed(service, w)
    seen = Watched(a)
    results = []

    def one(text):
        try:
            results.append(a.send(w, text, None))
        except SendFailed as error:
            results.append((error.outcome, error.status))

    threads = [threading.Thread(target=one, args=("message %d" % n,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)

    assert results == [("refused", 410)] * 4 and seen.posts() == [] and w not in service.threads


# ------------------------------------------------------ the inbox of this home --
#
# A sender that asks whether an inbox is there sends nothing to one the service has lost, as when its machine has been
# started again. So the read that finds its own inbox gone opens a new one and publishes it, and does not leave that to
# the next command: until then every partner who looks this home up is told that its inbox is closed.

def lost(service):
    """The service when its machine has been started again: it holds no inbox and no presence."""
    service.threads.clear()
    service.presence.clear()


def states(runtime):
    return [note["state"] for note in runtime.attention_taken()]


def said_in(entries):
    return sorted(entry["body"]["text"] for entry in entries)


def test_the_read_that_finds_its_inbox_gone_opens_a_new_one_and_publishes_it():
    service, a, b = pair()
    old = b.channels["inbox"]
    lost(service)

    assert b.read() == []

    new = b.channels["inbox"]
    assert new.w != old.w and new.w in service.threads and not new.gone
    assert service.presence[b.keys.public] == new.w
    assert states(b) == ["gone"]
    # A partner gets through by name at once, and what somebody writes to the old address is read as well.
    assert a.send("b", "by name", None)["w"] == new.w
    service.opened(old.w)
    direct(a, b, {"text": "at the old address"}, channel="inbox-%d" % old.expire_at)
    assert said_in(b.read()) == ["at the old address", "by name"]


def test_a_read_that_opened_the_inbox_again_waits_on_the_new_one():
    service, a, b = pair()
    old = b.channels["inbox"].w
    lost(service)
    real = b.client.read

    def read(w, read_key, after, wait, **limits):
        if wait and w != old and not service.threads[w]["messages"]:
            a.send("b", "while it waits", None)
        return real(w, read_key, after, wait, **limits)

    b.client.read = read
    began = time.monotonic()

    assert said_in(b.read(wait=20)) == ["while it waits"]
    assert time.monotonic() - began < 10


def test_an_inbox_lost_while_the_read_waits_is_opened_again_before_it_ends():
    service, a, b = pair()
    old = b.channels["inbox"].w
    real = b.client.read

    def read(w, read_key, after, wait, **limits):
        if wait:
            lost(service)
        return real(w, read_key, after, wait, **limits)

    b.client.read = read

    assert b.read(wait=1) == []

    assert b.channels["inbox"].w != old and service.presence[b.keys.public] == b.channels["inbox"].w
    assert states(b) == ["gone"]


@pytest.mark.parametrize("wait", [0, 1])
def test_when_no_new_inbox_can_be_opened_the_read_says_so_and_hands_over_the_rest(wait):
    service, a, b = pair()
    b.partner_add("carol", Keys.generate().public)
    older = next(label for label in b.channels if label != "inbox")
    b.attention_taken()
    old = b.channels["inbox"].w
    direct(a, b, {"text": "at the older inbox"}, channel=older)
    del service.threads[old]
    b.client.open_thread = lambda *given, **more: (503, {"error": "Service unavailable"}, None, None)

    assert said_in(b.read(wait=wait)) == ["at the older inbox"]

    assert sorted(states(b)) == ["gone", "rotation_failed"] and b.channels["inbox"].w == old


def as_a_command_of_its_own(runtime):
    """The runtime as a new process has it: it has not heard of its inbox yet."""
    runtime.channels["inbox"].heard = None


def test_a_send_asks_whether_the_inbox_of_this_home_is_there_before_it_gives_its_address():
    service, a, b = pair()
    old = a.channels["inbox"].w
    lost(service)
    b.read()
    as_a_command_of_its_own(a)
    seen = Watched(a)

    sent = a.send("b", "a question", None)

    new = a.channels["inbox"].w
    question = b.read()[0]["body"]
    assert seen.calls == [("gate", sent["w"]), ("gate", old), ("post", sent["w"])]
    assert question["reply_to"] == new != old and service.presence[a.keys.public] == new
    b.send(question["reply_to"], "the answer", None)
    assert said_in(a.read()) == ["the answer"]
    assert "gone" in states(a)


def test_the_inbox_of_this_home_is_asked_about_once_a_minute_at_most():
    service, a, b = pair()
    w, own = b.channels["inbox"].w, a.channels["inbox"]
    seen = Watched(a)
    a.send(w, "it was opened just now", None)
    assert seen.gates() == [w]
    own.heard -= 61
    a.send(w, "a minute later", None)
    a.send(w, "right after that", None)
    a.send(w, "answered on a channel of its own", None, "c" * 20)
    assert seen.gates() == [w, w, own.w, w, w]
    own.heard -= 61
    a.read()
    a.send(w, "and a read says it too", None)
    assert seen.gates() == [w, w, own.w, w, w, w] and a.channels["inbox"] is own


@pytest.mark.parametrize("answer", [(0, None, None), (429, {"error": "Too many reads"}, None), (503, {"error": "Service unavailable"}, None), (404, {"error": "Not found"}, None)])
def test_an_answer_that_says_nothing_about_the_inbox_of_this_home_changes_nothing(answer):
    service, a, b = pair()
    own = a.channels["inbox"]
    as_a_command_of_its_own(a)
    real = a.client.gate_timed
    a.client.gate_timed = lambda w: answer if w == own.w else real(w)

    a.send("b", "goes as before", None)

    assert b.read()[0]["body"]["reply_to"] == own.w and a.channels["inbox"] is own and states(a) == []


def test_a_send_that_cannot_give_an_address_that_is_there_sends_nothing():
    service, a, b = pair()
    del service.threads[a.channels["inbox"].w]
    as_a_command_of_its_own(a)
    a.client.open_thread = lambda *given, **more: (503, {"error": "Service unavailable"}, None, None)
    seen = Watched(a)

    with pytest.raises(RuntimeError, match="could not open inbox"):
        a.send("b", "a question", None)

    assert seen.posts() == [] and a.outbox == {}


def test_the_board_inbox_is_asked_about_before_its_address_is_given():
    service, a, b = pair()
    old = a.ensure_board_inbox()
    seen = Watched(a)
    assert a.ensure_board_inbox() is old and seen.calls == []
    old.heard = None
    assert a.ensure_board_inbox() is old and seen.calls == [("gate", old.w)]
    lost(service)
    old.heard = None

    new = a.ensure_board_inbox()

    assert new is a.channels["board"] and new.w != old.w and new.w in service.threads and old.gone
    assert states(a) == ["gone"]


def test_a_service_that_did_not_answer_is_asked_again_at_the_next_send():
    service, a, b = pair()
    own = a.channels["inbox"]
    as_a_command_of_its_own(a)
    real = a.client.gate_timed
    a.client.gate_timed = lambda w: (0, None, None) if w == own.w else real(w)
    a.send("b", "while the service is being started again", None)
    a.client.gate_timed = real
    lost(service)
    b.read()

    a.send("b", "a question", None)

    assert b.read()[0]["body"]["reply_to"] == a.channels["inbox"].w != own.w

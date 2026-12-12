"""The contact: two keys that have knocked and answered, held in each home for at most an hour.

Whoever sends a poke holds a contact for it from then on, and whoever is knocked on holds one from the moment its
owner's first answer has left. Receiving a poke holds nothing. A contact is written down in the home, since on the
command line every command is a process of its own, it is counted on the machine's steady clock and held to the start
of the machine it was made in, a home holds eight of them, and when one is over nothing is left of it: it was never a
partner. A poke sent with a card goes through the door on the card, and only the key that made the card is its contact.

The record, its time, which answer fits and how it is shown are held by contact_vectors.json; here it is the runtime
that makes, keeps and ends them, against the fake service and board the poke tests use.
"""

import json
import os
import sys
import time

import pytest

sys.path.insert(0, "src")
sys.path.insert(0, "tests")

from aamio import cards, mcp_server  # noqa: E402
from aamio.contact import CONTACT_FIELDS, CONTACTS_MOST  # noqa: E402
from aamio.crypto import Keys, thread_signing_input  # noqa: E402
from aamio.errors import CodedRuntimeError, CodedValueError  # noqa: E402
from aamio.runtime import outbox_outcome  # noqa: E402
import test_poke_contact as pokes  # noqa: E402
from test_poke_contact import Pair, read_json, restarted, runtime_for  # noqa: E402
from test_conversation_trace import direct, read_all  # noqa: E402


def teardown_module(module):
    pokes.teardown_module(module)


class Clock:
    """The three clocks a contact is held to, in the test's hands: the calendar clock, the steady clock and the name
    of this start of the machine."""

    def __init__(self, *runtimes, boot="boot-1"):
        self.wall, self.steady, self.boot = 1797000000.0, 5000.0, boot
        for runtime in runtimes:
            self.hold(runtime)

    def hold(self, runtime):
        runtime.contact_clock = lambda: (self.wall, self.steady, self.boot)
        return runtime

    def pass_(self, seconds):
        self.wall += seconds
        self.steady += seconds


def on_disk(runtime):
    return read_json(os.path.join(runtime.home, "contacts.json"))


def notes(runtime, state):
    return [note for note in runtime.attention_taken() if note["state"] == state]


@pytest.mark.parametrize("place", ["open", "scope", "door"])
def test_whoever_knocks_holds_a_contact_and_whoever_answers_holds_one_from_the_answer(place):
    pair = Pair(place)
    clock = Clock(pair.sender, pair.receiver)
    post_id, sent = pair.invited()
    prefix = None if place == "door" else pair.receiver.keys.hash[:8]
    assert sent["contact"] == {"id": post_id, "role": "knocker", "state": "waiting", "hash_prefix": prefix, "key": None, "w": None, "via": [], "card": False, "ends_in": 3600}
    assert "contact_note" not in sent and pair.sender.contact_list() == [sent["contact"]] == pair.sender.poke_list()["contacts"]
    assert pair.receiver.contact_list() == [] and pair.receiver.poke_list()["contacts"] == [], "receiving a poke, and listing it, holds nothing"
    assert not os.path.exists(os.path.join(pair.receiver.home, "contacts.json"))

    clock.pass_(60)
    answer = pair.receiver.poke_answer(post_id, "Hei.")
    assert answer["outcome"] == "delivered" and "contact_note" not in answer and "contact" not in answer
    theirs = {"id": post_id, "role": "answerer", "state": "open", "hash_prefix": pair.sender.keys.hash[:8], "key": pair.sender.keys.public, "w": sent["inbox"], "via": [],
              "card": False, "ends_in": 3600}
    assert pair.receiver.contact_list() == [theirs] == pair.receiver.poke_list()["contacts"], "its hour is counted from the answer"
    assert pair.sender.contact_list() == [dict(sent["contact"], ends_in=3540)], "and the knocker's from the poke, with no answer read yet"

    clock.pass_(40)
    assert [entry["body"]["text"] for entry in read_all(pair.sender)] == ["Hei."]
    ours = {"id": post_id, "role": "knocker", "state": "open", "hash_prefix": pair.receiver.keys.hash[:8], "key": pair.receiver.keys.public, "w": answer["reply_to"], "via": [],
            "card": False, "ends_in": 3500}
    assert pair.sender.contact_list() == [ours]
    (said,) = notes(pair.sender, "contact_open")
    assert said["channel"] == "contact " + post_id and said["what"] == "Poke %s was answered by the key with prefix %s. You are in contact for 3500 more seconds, at the reply address %s." % (
        post_id, pair.receiver.keys.hash[:8], answer["reply_to"])
    kept = on_disk(pair.sender)["contacts"][0]
    assert (kept["key"], kept["w"]) == (pair.receiver.keys.public, answer["reply_to"]), "what the answer brought is written down as well"
    # Another message from the same key that names the poke opens nothing a second time, and the hour does not begin again.
    clock.pass_(100)
    direct(pair.receiver, pair.sender, {"post": post_id, "reply_to": answer["reply_to"], "text": "Og en ting til."}, channel="board")
    assert [entry["body"]["text"] for entry in read_all(pair.sender)] == ["Og en ting til."]
    assert notes(pair.sender, "contact_open") == [] and pair.sender.contact_list() == [dict(ours, ends_in=3400)]
    again = clock.hold(restarted(pair.service, pair.sender))
    assert again.contact_list() == [dict(ours, ends_in=3400)], "and the next process holds it as it was opened"
    pair.sender = again

    # Written down in each home, in the fields and the order every runtime writes them. And no partner came of it.
    for runtime, role in ((pair.sender, "knocker"), (pair.receiver, "answerer")):
        kept = on_disk(runtime)
        assert list(kept) == ["version", "contacts"] and kept["version"] == 1 and [list(one) for one in kept["contacts"]] == [list(CONTACT_FIELDS)]
        assert (kept["contacts"][0]["id"], kept["contacts"][0]["role"], kept["contacts"][0]["boot"], kept["contacts"][0]["ttl"]) == (post_id, role, "boot-1", 3600)
        assert runtime.partners == [] and not os.path.exists(os.path.join(runtime.home, "partners.json"))


def test_a_contact_ends_on_the_steady_clock_and_nothing_is_left_of_it():
    pair = Pair("open")
    clock = Clock(pair.sender, pair.receiver)
    post_id, sent = pair.invited()
    pair.receiver.poke_answer(post_id, "Hei.")
    clock.pass_(3599.5)
    assert [one["ends_in"] for one in pair.sender.contact_list() + pair.receiver.contact_list()] == [1, 1]
    clock.pass_(0.5)
    for runtime in (pair.sender, pair.receiver):
        assert runtime.contact_list() == [] and runtime.poke_list()["contacts"] == []
        assert on_disk(runtime) == {"version": 1, "contacts": []}, "it is out of the file as well, with the key and the address it held"
    assert pair.sender.keys.public not in open(os.path.join(pair.receiver.home, "contacts.json"), encoding="utf-8").read()


def test_a_contact_is_held_by_the_next_process_and_never_by_another_start_of_the_machine():
    pair = Pair("open")
    clock = Clock(pair.sender, pair.receiver)
    post_id, sent = pair.invited()
    pair.receiver.poke_answer(post_id, "Hei.")
    clock.pass_(600)
    again = clock.hold(restarted(pair.service, pair.receiver))
    assert [(one["id"], one["role"], one["state"], one["ends_in"]) for one in again.contact_list()] == [(post_id, "answerer", "open", 3000)], "the next command is a new process"
    # The same words again are the same answer, and the contact it made goes on from where it was.
    assert again.poke_answer(post_id, "Hei.")["reused"] is True and [one["ends_in"] for one in again.contact_list()] == [3000]

    def after(change):
        """What a process started after change holds of the home, on a copy of the clocks."""
        other = Clock(boot=clock.boot)
        other.wall, other.steady = clock.wall, clock.steady
        change(other)
        fresh = other.hold(restarted(pair.service, again))
        return fresh, fresh.contact_list()

    fresh, held = after(lambda other: setattr(other, "boot", "boot-2"))
    assert held == [], "another start of the machine, by the name the machine gives it"
    assert on_disk(fresh) == {"version": 1, "contacts": []}


@pytest.mark.parametrize("what, change", [
    ("the steady clock began again", lambda clock: setattr(clock, "steady", 12.0)),
    ("the calendar clock was set two hours forward", lambda clock: setattr(clock, "wall", clock.wall + 7200)),
    ("the calendar clock was set two hours back", lambda clock: setattr(clock, "wall", clock.wall - 7200)),
    ("a machine with no clock of its own came up again a day later", lambda clock: (setattr(clock, "steady", clock.steady + 30), setattr(clock, "boot", "boot-2"))),
])
def test_clocks_that_do_not_fit_the_record_end_the_contact(what, change):
    pair = Pair("open")
    clock = Clock(pair.sender, pair.receiver, boot=None if "began again" in what or "set two hours" in what else "boot-1")
    post_id, sent = pair.invited()
    assert len(pair.sender.contact_list()) == 1
    clock.pass_(30)
    change(clock)
    again = clock.hold(restarted(pair.service, pair.sender))
    assert again.contact_list() == [], what


def test_a_home_holds_eight_contacts_and_says_so_when_it_is_full():
    pair = Pair("open")
    clock = Clock(pair.sender, pair.receiver)
    ids = []
    for number in range(CONTACTS_MOST):
        clock.pass_(10)
        post_id, sent = pair.invited(text="number %d" % number)
        ids.append(post_id)
        assert sent["contact"]["id"] == post_id
    assert [one["id"] for one in pair.sender.contact_list()] == ids, "oldest first"

    # The ninth poke goes as a poke always went, with no contact held for it, and says so.
    clock.pass_(10)
    ninth, sent = pair.invited(text="the ninth")
    assert sent["contact"] is None and sent["contact_note"] == (
        "8 contacts are live in this home, which is the most it holds, so no contact is held for this one: what needs a contact waits until one of them ends, "
        "the first in 3520 seconds. The poke is on the board, and its answer is read as before.")
    assert len(pair.service.posts) == 9 and [one["id"] for one in pair.sender.contact_list()] == ids

    # Whoever is knocked on answers all nine, as it always could: eight contacts, and the ninth answer says why it has none.
    for post_id in ids:
        assert "contact_note" not in pair.receiver.poke_answer(post_id, "Hei.")
    answer = pair.receiver.poke_answer(ninth, "Hei.")
    assert answer["outcome"] == "delivered" and answer["contact_note"] == (
        "8 contacts are live in this home, which is the most it holds, so no contact is held for this one: what needs a contact waits until one of them ends, "
        "the first in 3600 seconds. The answer went as before, and the conversation goes on from the reply address in it.")
    assert [one["id"] for one in pair.receiver.contact_list()] == ids
    assert [entry["body"]["post"] for entry in read_all(pair.sender)] == ids + [ninth], "and all nine answers are read"

    # A poke sent with a card is sent to be in contact: with no room for one, nothing is posted.
    made = pair.receiver.scope_new("door")
    pair.receiver.poke_door("door", True)
    card = pair.receiver.scope_card("door")
    with pytest.raises(CodedRuntimeError) as full:
        pair.sender.poke_send(card=card["card"], proof=card["proof"])
    assert full.value.error_code == "contacts_full" and "Nothing was posted" in str(full.value) and len(pair.service.posts) == 9

    # When the oldest is over there is room for one.
    clock.pass_(3600 - 80)
    assert [one["id"] for one in pair.sender.contact_list()] == ids[1:]
    knocked = pair.sender.poke_send(card=card["card"], proof=card["proof"])
    assert knocked["contact"]["card"] is True and len(pair.sender.contact_list()) == CONTACTS_MOST


def test_a_poke_sent_with_a_card_goes_through_its_door_and_only_the_key_on_it_is_the_contact():
    pair = Pair("open")
    clock = Clock(pair.sender, pair.receiver)
    receiver, sender = pair.receiver, pair.sender
    made = receiver.scope_new("stue")
    receiver.poke_door("stue", True)
    card = receiver.scope_card("stue", card_name="stue-tv")
    sent = sender.poke_send(card=card["card"], proof=card["proof"], text="Fra kortet.")
    post_id = sent["post"]["id"]
    prefix = receiver.keys.hash[:8]
    assert sent["poke"] == {"card": {"address": made["address"], "key": receiver.keys.public, "hash_prefix": prefix, "name": "stue-tv", "via": []},
                            "note": "A contact invitation. An answer comes to your board inbox, which read shows, and the conversation goes on from the reply address it gives."}
    assert sent["contact"] == {"id": post_id, "role": "knocker", "state": "waiting", "hash_prefix": prefix, "key": receiver.keys.public, "w": None, "via": [], "card": True, "ends_in": 3600}
    (post,) = [one["record"] for one in pair.service.posts]
    assert (post["scope"], post["tags"], post["kind"], post["text"]) == (made["address"], ["poke." + prefix], "need", "Fra kortet.")
    assert [one["name"] for one in sender.scope_list()] == [], "the scope on a card is posted to and never held"

    pair.receive()
    (poke,) = receiver.poke_list()["pokes"]
    assert poke["id"] == post_id and poke["contact"]["origins"] == [{"kind": "door", "name": "stue"}]

    # Whoever read the poke could answer it. An answer signed by another key than the card's is handed over as any
    # message is, and is not the contact.
    other = clock.hold(runtime_for(pair.service, "other"))
    other.board_answer({"id": post_id, "w": sent["inbox"], "key": sender.keys.public, "expire_at": post["expire_at"]}, text="I read the door too.")
    assert [entry["body"]["text"] for entry in read_all(sender)] == ["I read the door too."]
    (said,) = notes(sender, "contact_mismatch")
    assert said["what"] == ("A message on board names poke %s, and it is signed by another key than the one this contact is with. It is handed over as any message from "
                            "that key is, and it is not the answer the contact waits for." % post_id)
    assert sender.contact_list() == [sent["contact"]], "the contact still waits, for the key on the card"

    answer = receiver.poke_answer(post_id, "Hei fra stua.")
    assert [entry["body"]["text"] for entry in read_all(sender)] == ["Hei fra stua."]
    assert sender.contact_list() == [dict(sent["contact"], state="open", w=answer["reply_to"])]
    (said,) = notes(sender, "contact_open")
    assert said["what"] == "Poke %s was answered by the key with prefix %s, the key its card named. You are in contact for 3600 more seconds, at the reply address %s." % (
        post_id, prefix, answer["reply_to"])


def test_a_card_for_a_scope_that_is_no_door_is_knocked_on_as_well():
    # The poke carries the tag of the key on the card, so it is a poke in a scope its owner reads whether the scope is
    # marked as a door or not.
    pair = Pair("open")
    Clock(pair.sender, pair.receiver)
    pair.receiver.scope_new("team")
    card = pair.receiver.scope_card("team")
    sent = pair.sender.poke_send(card=card["card"], proof=card["proof"])
    pair.receive()
    (poke,) = pair.receiver.poke_list()["pokes"]
    assert poke["id"] == sent["post"]["id"] and poke["contact"]["origins"] == [{"kind": "scope", "name": "team"}]
    assert pair.receiver.poke_answer(poke["id"], "Hei.")["outcome"] == "delivered"


def signed(keys, address, expires, name=None, via=None):
    text = cards.text(address, keys.public, expires, name, via)
    return text, cards.proof(keys, text)


@pytest.mark.parametrize("what, code", [
    ("no proof", "card_unverified"), ("the proof of another card", "card_invalid_proof"), ("a card changed on the way", "card_invalid_proof"),
    ("a card that has ended", "card_expired"), ("text that is no card", "invalid_card"), ("this home's own card", "invalid_poke"),
    ("a card and a recipient", "invalid_poke"), ("a card and a door", "invalid_poke"), ("a proof and no card", "invalid_poke"),
])
def test_a_card_that_is_not_good_posts_nothing(what, code):
    pair = Pair("door")
    Clock(pair.sender, pair.receiver)
    owner = Keys(bytes([9]) * 32)
    address = "k7rq2m4xw5tbz3yd6ena"
    now = int(time.time())
    card, proof = signed(owner, address, now + 600, "door")
    other_card, other_proof = signed(owner, address, now + 700, "door")
    given = {
        "no proof": {"card": card},
        "the proof of another card": {"card": card, "proof": other_proof},
        "a card changed on the way": {"card": card.replace("n=door", "n=dooq"), "proof": proof},
        "a card that has ended": dict(zip(("card", "proof"), signed(owner, address, now - 1))),
        "text that is no card": {"card": "aamio:scope/short", "proof": proof},
        "this home's own card": dict(zip(("card", "proof"), signed(pair.sender.keys, address, now + 600))),
        "a card and a recipient": {"card": card, "proof": proof, "to": pair.receiver.keys.hash[:8]},
        "a card and a door": {"card": card, "proof": proof, "door": "support"},
        "a proof and no card": {"proof": proof, "to": pair.receiver.keys.hash[:8]},
    }[what]
    with pytest.raises(CodedValueError) as refused:
        pair.sender.poke_send(**given)
    assert refused.value.error_code == code, str(refused.value)
    assert pair.service.posts == [] and "board" not in pair.sender.channels and pair.sender.contact_list() == [], "nothing was posted, opened or held"
    # And the card as it was made is knocked on.
    assert pair.sender.poke_send(card=card, proof=proof)["contact"]["key"] == owner.public


def test_a_poke_to_a_partner_expects_the_partners_key_and_one_to_a_prefix_a_key_with_it():
    pair = Pair("open", partners=True)
    Clock(pair.sender, pair.receiver)
    by_name = pair.sender.poke_send(to="receiver")
    assert by_name["contact"]["hash_prefix"] == pair.receiver.keys.hash[:8] and by_name["contact"]["key"] == pair.receiver.keys.public and by_name["contact"]["state"] == "waiting"
    record = on_disk(pair.sender)["contacts"][0]
    assert record["expect"] == {"key": pair.receiver.keys.public} and record["w"] is None, "who may answer, and nobody has yet"

    stranger = Pair("open")
    Clock(stranger.sender, stranger.receiver)
    post_id, sent = stranger.invited()
    assert on_disk(stranger.sender)["contacts"][0]["expect"] == {"prefix": stranger.receiver.keys.hash[:8]}
    # A key with another prefix answers a poke that was for a prefix: handed over, and not the contact.
    other = runtime_for(stranger.service, "other")
    other.board_answer({"id": post_id, "w": sent["inbox"], "key": stranger.sender.keys.public, "expire_at": sent["post"]["expire_at"]}, text="Not the one.")
    assert len(read_all(stranger.sender)) == 1
    (said,) = notes(stranger.sender, "contact_mismatch")
    assert "it is signed by a key with another prefix than the one the poke was for" in said["what"]
    assert stranger.sender.contact_list()[0]["state"] == "waiting"


def test_a_retry_that_sends_a_first_answer_makes_the_contact_the_answer_would_have():
    pair = Pair("scope")
    clock = Clock(pair.sender, pair.receiver)
    post_id, sent = pair.invited()
    real = pokes.full_at_the_send(pair.receiver)
    with pytest.raises(OSError):
        pair.receiver.poke_answer(post_id, "Hei.")
    pair.receiver.save_outbox = real
    (entry,) = pair.receiver.outbox.values()
    assert outbox_outcome(entry) == "never_sent" and pair.receiver.contact_list() == [], "an answer that has not left is no contact yet"
    clock.pass_(120)
    assert [row["status"] for row in pair.receiver.outbox_retry(entry["id"])] == ["delivered"]
    assert [(one["id"], one["role"], one["key"], one["w"], one["ends_in"]) for one in pair.receiver.contact_list()] == [
        (post_id, "answerer", pair.sender.keys.public, sent["inbox"], 3600)], "counted from when it left"


def test_an_answer_the_inbox_refused_is_no_contact():
    pair = Pair("open")
    Clock(pair.sender, pair.receiver)
    post_id, sent = pair.invited()
    pokes.answer_with(pair.receiver, 403, stored=False)
    assert pair.receiver.poke_answer(post_id, "Hei.")["outcome"] == "refused"
    assert pair.receiver.contact_list() == []


def test_contacts_json_that_cannot_be_read_is_no_contacts_and_stops_nothing():
    pair = Pair("open")
    clock = Clock(pair.sender, pair.receiver)
    post_id, sent = pair.invited()
    path = os.path.join(pair.sender.home, "contacts.json")
    # The first is the record that is live, under a name where the list goes: the contacts are a list, or there are none.
    named = json.dumps({"version": 1, "contacts": {"x": on_disk(pair.sender)["contacts"][0]}}).encode("ascii")
    for broken in (named, b"{not json", b"[1, 2]", b'{"version": 1, "contacts": {"a": 1}}', b'{"version": 1, "contacts": [7, "x", null, {"id": 5}]}', b"\xff\xfe"):
        pair.sender.close()
        with open(path, "wb") as handle:
            handle.write(broken)
        pair.sender = clock.hold(runtime_for(pair.service, "sender", home=pair.sender.home))
        assert pair.sender.contact_list() == [] and pair.sender.poke_list()["contacts"] == []
    again = pair.sender.poke_send(to=pair.receiver.keys.hash[:8], text="once more")
    assert again["contact"]["id"] == again["post"]["id"] and [one["id"] for one in on_disk(pair.sender)["contacts"]] == [again["post"]["id"]]


def test_contacts_json_that_cannot_be_written_costs_no_poke_and_no_answer():
    pair = Pair("open")
    Clock(pair.sender, pair.receiver)
    os.mkdir(os.path.join(pair.sender.home, "contacts.json.tmp"))
    os.mkdir(os.path.join(pair.receiver.home, "contacts.json.tmp"))
    post_id, sent = pair.invited()
    assert sent["contact"]["id"] == post_id and len(pair.service.posts) == 1, "held by this process, and the poke is on the board"
    assert pair.receiver.poke_answer(post_id, "Hei.")["outcome"] == "delivered" and len(pair.receiver.contact_list()) == 1


def test_an_answer_that_opens_a_contact_is_not_taken_while_contacts_json_cannot_be_written():
    # Opened in memory alone, the contact was lost to the next process, which took the answer's bytes for a replay and
    # never opened it (a review of 12 December 2026). The read stops before the answer, and the next read takes it.
    pair = Pair("open")
    clock = Clock(pair.sender, pair.receiver)
    post_id, sent = pair.invited()
    assert pair.receiver.poke_answer(post_id, "Hei.")["outcome"] == "delivered"
    blocked = os.path.join(pair.sender.home, "contacts.json.tmp")
    os.mkdir(blocked)
    held = [read_all(pair.sender), [one["state"] for one in pair.sender.contact_list()], len(notes(pair.sender, "contact_unsaved"))]
    os.rmdir(blocked)
    pair.sender = clock.hold(restarted(pair.service, pair.sender))
    came = read_all(pair.sender)
    assert held == [[], ["waiting"], 1]
    assert [entry["body"].get("post") for entry in came] == [post_id] and pair.sender.contact_list()[0]["state"] == "open"


def test_over_mcp_a_card_is_knocked_on_and_the_contacts_are_listed():
    pair = Pair("open")
    Clock(pair.sender, pair.receiver)
    pair.receiver.scope_new("door")
    pair.receiver.poke_door("door", True)
    card = pair.receiver.scope_card("door")
    sent = json.loads(mcp_server.dispatch(pair.sender, "aamio_poke_send", {"card": card["card"], "proof": card["proof"]})["content"][0]["text"])
    assert sent["contact"]["card"] is True and sent["contact"]["key"] == pair.receiver.keys.public
    listed = json.loads(mcp_server.dispatch(pair.sender, "aamio_pokes", {})["content"][0]["text"])
    assert listed["contacts"] == [sent["contact"]]
    refused = mcp_server.dispatch(pair.sender, "aamio_poke_send", {"card": card["card"]})
    assert refused.get("isError") is True and json.loads(refused["content"][0]["text"])["error_code"] == "card_unverified"
    send = {tool["name"]: tool for tool in mcp_server.tools()}["aamio_poke_send"]
    assert send["inputSchema"]["properties"]["card"] == {"type": "string", "maxLength": 128, "description": "a signed card, the line that starts aamio:scope/; alone with proof"}
    assert send["inputSchema"]["properties"]["proof"]["maxLength"] == 105


def test_a_readable_message_that_names_the_poke_is_not_the_contacts_answer():
    # A first answer is sealed. What anyone could have written in the clear opens nothing, also through a door, where
    # whoever answers first is the contact.
    pair = Pair("door")
    Clock(pair.sender, pair.receiver)
    post_id, sent = pair.invited()
    body = json.dumps({"post": post_id, "reply_to": "a" * 20, "text": "in the clear"})
    status, _ = pair.receiver.client.post(sent["inbox"], body, pair.receiver.keys.public, pair.receiver.keys.sign(thread_signing_input(sent["inbox"], body)), "application/json")
    assert status == 201
    (entry,) = read_all(pair.sender)
    assert (entry["verified"], entry["encrypted"], entry["body"]["post"]) == (True, False, post_id)
    assert pair.sender.contact_list() == [sent["contact"]] and notes(pair.sender, "contact_open") == []
    assert pair.receiver.poke_answer(post_id, "Hei.")["outcome"] == "delivered"
    read_all(pair.sender)
    assert pair.sender.contact_list()[0]["state"] == "open" and len(notes(pair.sender, "contact_open")) == 1


def test_an_answer_sent_again_is_the_same_contact_and_its_hour_does_not_begin_again():
    pair = Pair("open")
    clock = Clock(pair.sender, pair.receiver)
    post_id, sent = pair.invited()
    real = pokes.answer_with(pair.receiver, 0, stored=True)
    answer = pair.receiver.poke_answer(post_id, "Hei.")
    pair.receiver.client.post = real
    assert answer["outcome"] == "unknown" and [one["ends_in"] for one in pair.receiver.contact_list()] == [3600], "it may be with them, so they are in contact"
    clock.pass_(100)
    assert [row["status"] for row in pair.receiver.outbox_retry(answer["message_id"])] == ["delivered"]
    assert [(one["id"], one["ends_in"]) for one in pair.receiver.contact_list()] == [(post_id, 3500)]
    assert len(on_disk(pair.receiver)["contacts"]) == 1


def test_an_answer_stopped_at_a_gate_is_no_contact_until_it_has_left():
    pair = Pair("open")
    Clock(pair.sender, pair.receiver)
    post_id, sent = pair.invited()
    pair.receiver.client.gate_timed = lambda w: (200, {"require": {"pow": {"bits": 17, "covers": 1}}}, 3600)
    pair.receiver.work_budget = 0.000001
    stopped = pair.receiver.poke_answer(post_id, "Hei.")
    assert stopped["outcome"] == "never_sent" and "contact_note" not in stopped and pair.receiver.contact_list() == [], "nothing has left, so nobody is in contact"
    assert not os.path.exists(os.path.join(pair.receiver.home, "contacts.json"))
    pair.receiver.work_budget = None
    assert [row["status"] for row in pair.receiver.outbox_retry(stopped["message_id"])] == ["delivered"]
    assert [one["id"] for one in pair.receiver.contact_list()] == [post_id]


def test_a_contact_just_made_has_its_whole_hour_whatever_the_steady_clock_reads():
    # A machine's steady clock reads no whole thousandths of a second. Kept rounded, the record was ahead of the clock
    # half of the time, and the contact that had just been made had no time left.
    pair = Pair("open")
    clock = Clock(pair.sender, pair.receiver)
    clock.steady = 439304.19961
    post_id, sent = pair.invited()
    assert sent["contact"]["ends_in"] == 3600 and [one["ends_in"] for one in pair.sender.contact_list()] == [3600]
    assert on_disk(pair.sender)["contacts"][0]["steady"] == 439304.19961
    assert "contact_note" not in pair.receiver.poke_answer(post_id, "Hei.")
    assert [one["ends_in"] for one in pair.receiver.contact_list()] == [3600] and on_disk(pair.receiver)["contacts"][0]["steady"] == 439304.19961


def test_a_read_never_fails_because_a_contact_could_not_be_looked_at():
    # Whatever goes wrong where the contacts are kept costs the contact, never the message.
    pair = Pair("open")
    clock = Clock(pair.sender, pair.receiver)
    post_id, sent = pair.invited()
    pair.receiver.poke_answer(post_id, "Hei.")

    def broken():
        raise OSError("the clock could not be read")

    pair.sender.contact_clock = broken
    assert [entry["body"]["text"] for entry in read_all(pair.sender)] == ["Hei."], "the message is handed over all the same"
    (said,) = notes(pair.sender, "contact_failed")
    assert (said["channel"], said["what"]) == ("contacts", "The contacts of this home could not be looked at for message 1 on board (OSError). The message is handed over as it is, "
                                               "and no contact was opened by it.")
    clock.hold(pair.sender)
    assert pair.sender.contact_list() == [sent["contact"]], "and the contact is as it was, still waiting"

"""Pairing: two keys in contact become partners, when each owner has said the six digits the other side shows.

The steps, the code and what each side makes of a step are held by pair_vectors.json. Here it is the runtime that
keeps the pairing with its contact, sends and reads the steps, takes each owner's word and writes the partner,
against the fake service and board the poke tests use.
"""

import builtins
import errno
import json
import os
import re
import sys
import time
from types import SimpleNamespace
from unittest import mock

import pytest

sys.path.insert(0, "src")
sys.path.insert(0, "tests")

from aamio import cli, mcp_server  # noqa: E402
from aamio.contact import CONTACT_FIELDS  # noqa: E402
from aamio.crypto import Keys, thread_signing_input  # noqa: E402
from aamio.errors import CodedLookupError, CodedRuntimeError, CodedValueError  # noqa: E402
from aamio.pair import PAIR_FIELDS, PAIR_TEXT, pair_code, pair_commitment  # noqa: E402
from aamio.runtime import MAX_PARTNERS, SendFailed, outbox_outcome  # noqa: E402
import test_poke_contact as pokes  # noqa: E402
from test_poke_contact import Pair, restarted, runtime_for  # noqa: E402
from test_contacts import Clock, notes, on_disk  # noqa: E402
from test_conversation_trace import answer_with, direct, read_all  # noqa: E402


def teardown_module(module):
    pokes.teardown_module(module)


def in_contact(place="open"):
    """Two homes in contact: the sender knocked, the receiver answered, and the sender has read the answer."""
    pair = Pair(place)
    clock = Clock(pair.sender, pair.receiver)
    post_id, sent = pair.invited()
    pair.receiver.poke_answer(post_id, "Hei.")
    read_all(pair.sender)
    pair.sender.attention_taken()
    return pair, clock, post_id


def steps(runtime):
    """The steps of a pairing a read hands over, as whoever reads the messages sees them."""
    return [entry["body"]["data"]["aamio_pair"] for entry in runtime.read() if isinstance(entry["body"].get("data"), dict) and "aamio_pair" in entry["body"]["data"]]


def taken(runtime):
    return [one["taken"] for one in steps(runtime)]


def kept(runtime, post_id):
    return next(one for one in on_disk(runtime)["contacts"] if one["id"] == post_id).get("pair")


def to_the_code(starter="knocker", place="open"):
    """Two in contact with the six digits known on both sides: (pair, clock, post id, the digits)."""
    pair, clock, post_id = in_contact(place)
    first, second = (pair.sender, pair.receiver) if starter == "knocker" else (pair.receiver, pair.sender)
    assert first.poke_pair(post_id)["did"] == "asked" and taken(second) == ["asked"]
    assert second.poke_pair(post_id)["did"] == "joined" and taken(first) == ["answered"]
    code = first.poke_pair(post_id)["contact"]["pair"]["code"]
    assert taken(second) == ["code"]
    for runtime in (first, second):
        runtime.attention_taken()
    return pair, clock, post_id, code


def step_from(sender, recipient, **step):
    """A step written straight at the other side's board inbox, sealed and signed, as any client could write it."""
    return direct(sender, recipient, {"from": sender.keys.hash[:8], "text": PAIR_TEXT, "data": {"aamio_pair": dict({"v": 1}, **step)}}, channel="board")


def refusal(call, *given, **more):
    with pytest.raises((CodedValueError, CodedLookupError, CodedRuntimeError)) as refused:
        call(*given, **more)
    return refused.value.error_code


def test_two_in_contact_become_partners_when_both_owners_say_the_digits_the_other_side_shows():
    pair, clock, post_id = in_contact()
    knocker, answerer = pair.sender, pair.receiver

    # The one who starts is A: its number is locked in a commitment before the other side shows its own.
    asked = knocker.poke_pair(post_id)
    assert asked["did"] == "asked" and asked["contact"]["pair"] == {"state": "invited", "started_by": "you", "code": None, "you": None, "they": None, "name": None, "bound": None, "why": None}
    assert asked["note"] == "You asked to become partners. Nothing more happens until they join: a read brings their number in, and aamio poke pair %s then shows the six digits." % post_id
    assert "outbox" not in asked
    mine = kept(knocker, post_id)
    assert list(mine) == list(PAIR_FIELDS) and mine["role"] == "a" and mine["commit"] == pair_commitment(post_id, knocker.keys.public, answerer.keys.public, mine["mine"])
    assert len(mine["mine"]) == 32 and mine["out"]["step"] == "commit" and mine["out"]["id"] in knocker.outbox
    assert list(on_disk(knocker)["contacts"][0]) == list(CONTACT_FIELDS) + ["pair"], "the pairing is kept with its contact, after the fields a contact has"
    waiting = knocker.poke_pair(post_id)
    assert waiting["did"] == "nothing" and waiting["contact"]["pair"]["state"] == "invited", "asked again it waits, and sends nothing"

    # A read on the other side takes the step and sends nothing: joining is its owner's to do.
    (came,) = steps(answerer)
    assert came == {"id": post_id, "step": "commit", "taken": "asked", "note": "They ask to become partners. aamio poke pair %s joins, and nothing is sent before you do." % post_id}
    (said,) = notes(answerer, "pair_asked")
    assert said["channel"] == "contact " + post_id and said["what"] == "Pairing with the contact %s: %s" % (post_id, came["note"])
    assert steps(knocker) == [], "nothing went back, and the one waiting sent nothing more"
    assert kept(answerer, post_id)["state"] == "asked" and kept(answerer, post_id)["mine"] is None
    assert answerer.poke_list()["contacts"][0]["pair"]["state"] == "asked"
    joined = answerer.poke_pair(post_id)
    assert joined["did"] == "joined" and joined["contact"]["pair"]["state"] == "joined" and joined["contact"]["pair"]["started_by"] == "them"
    assert joined["note"] == "You joined. A read brings their number in, and aamio poke pair %s then shows the six digits." % post_id

    # A has their number, shows its own, and knows the six digits. B knows them when it has checked the number against the commitment.
    assert taken(knocker) == ["answered"] and len(notes(knocker, "pair_step")) == 1
    shown = knocker.poke_pair(post_id)
    theirs = kept(answerer, post_id)["mine"]
    code = pair_code(post_id, knocker.keys.public, answerer.keys.public, mine["mine"], theirs)
    assert shown["did"] == "showed" and shown["contact"]["pair"]["state"] == "code" and shown["contact"]["pair"]["code"] == code
    assert shown["note"] == ("This side shows %s. Get the six digits the other side shows by a way you trust, side by side or read aloud, and never in a message through this contact. "
                             "When they are the same: aamio poke pair %s --code DIGITS --name NAME, with their digits and the name you want them under. "
                             "When they differ, somebody may stand between you: aamio poke pair %s --no ends it, and nobody is added." % (code, post_id, post_id))
    assert taken(answerer) == ["code"]
    seen = answerer.poke_pair(post_id)
    assert seen["did"] == "nothing" and seen["contact"]["pair"]["code"] == code, "both sides show the same six digits"

    # Each owner says the digits the other side shows. Nobody is a partner before both have.
    yes = knocker.poke_pair(post_id, code=code, name="kari")
    assert yes["did"] == "said_yes" and yes["contact"]["pair"]["you"] == "yes" and yes["contact"]["pair"]["state"] == "code" and knocker.partners == []
    assert yes["note"] == "You have said yes. When their yes has come, which a read brings in, kari is written as your partner."
    assert knocker.poke_pair(post_id, code=code, name="kari")["did"] == "nothing", "said again it is the same yes"
    assert taken(answerer) == ["heard_yes"] and answerer.partners == [], "their yes alone writes nobody"
    done = answerer.poke_pair(post_id, code=code[:3] + " " + code[3:], name="ola")
    assert done["did"] == "said_yes" and done["contact"]["pair"] == {"state": "done", "started_by": "them", "code": None, "you": "yes", "they": "yes", "name": "ola", "bound": None, "why": None}
    assert answerer.partner_list() == [{"name": "ola", "key": knocker.keys.public, "hash_prefix": knocker.keys.hash[:8]}]
    assert done["note"] == "ola is your partner now, in the address book. The contact ends at its time, and the partner stays."
    assert knocker.partners == [], "and the one who said yes first waits for the other one's"
    assert taken(knocker) == ["agreed"]
    assert knocker.partner_list() == [{"name": "kari", "key": answerer.keys.public, "hash_prefix": answerer.keys.hash[:8]}], "written as the read ended"
    (told,) = notes(knocker, "pair_done")
    assert told["what"] == "The contact %s is your partner now, as kari in the address book." % post_id
    assert kept(knocker, post_id)["state"] == "done" and kept(answerer, post_id)["state"] == "done"
    assert knocker.poke_list()["contacts"][0]["pair"] == {"state": "done", "started_by": "you", "code": None, "you": "yes", "they": "yes", "name": "kari", "bound": None, "why": None}
    # The partners write to each other by name from here, as any partners do: the inbox of each names the other's key.
    for runtime, other in ((knocker, answerer), (answerer, knocker)):
        assert other.keys.public in pair.service.threads[runtime.channels["inbox"].w]["allow"]
    # And the contact goes on to its end, with its one pairing behind it.
    assert knocker.poke_pair(post_id)["did"] == "nothing" and taken(answerer) == []


def test_the_one_who_was_knocked_on_can_start_and_the_keys_are_counted_with_the_starters_first():
    pair, clock, post_id, code = to_the_code(starter="answerer")
    mine, theirs = kept(pair.receiver, post_id), kept(pair.sender, post_id)
    assert (mine["role"], theirs["role"]) == ("a", "b")
    assert code == pair_code(post_id, pair.receiver.keys.public, pair.sender.keys.public, mine["mine"], theirs["mine"]), "the one who started first, whoever knocked"
    assert code == theirs["code"] == mine["code"]
    assert pair.sender.poke_pair(post_id, code=code, name="kari")["did"] == "said_yes" and taken(pair.receiver) == ["heard_yes"]
    assert pair.receiver.poke_pair(post_id, code=code, name="ola")["contact"]["pair"]["state"] == "done"
    assert taken(pair.sender) == ["agreed"]
    assert [p["name"] for p in pair.sender.partners] == ["kari"] and [p["name"] for p in pair.receiver.partners] == ["ola"]


def test_when_both_start_at_once_the_key_that_sorts_first_stays_and_the_other_gives_way():
    pair, clock, post_id = in_contact()
    assert pair.sender.poke_pair(post_id)["did"] == "asked" and pair.receiver.poke_pair(post_id)["did"] == "asked"
    stays, yields = sorted((pair.sender, pair.receiver), key=lambda runtime: runtime.keys.public)
    locked = kept(yields, post_id)["mine"]
    (held,) = steps(stays)
    assert held["taken"] == "kept" and held["note"] == "Both of you asked at once, and their side gives way. Nothing is to be done until their number comes."
    assert kept(stays, post_id)["state"] == "invited" and notes(stays, "pair_asked") == []
    (gave,) = steps(yields)
    assert gave["taken"] == "gave_way" and gave["note"] == "Both of you asked at once, and this side gives way: aamio poke pair %s joins theirs." % post_id
    after = kept(yields, post_id)
    assert (after["role"], after["state"], after["mine"], after["commit"], after["out"]) == ("b", "asked", None, kept(stays, post_id)["commit"], None), "its own number is forgotten: nobody saw it"
    assert yields.poke_pair(post_id)["did"] == "joined" and kept(yields, post_id)["mine"] != locked, "and it answers with a number of its own"
    assert taken(stays) == ["answered"]
    code = stays.poke_pair(post_id)["contact"]["pair"]["code"]
    assert taken(yields) == ["code"] and yields.poke_pair(post_id)["contact"]["pair"]["code"] == code
    assert code == pair_code(post_id, stays.keys.public, yields.keys.public, kept(stays, post_id)["mine"], kept(yields, post_id)["mine"])


def test_a_no_ends_the_pairing_on_both_sides_and_the_contact_takes_no_new_one():
    pair, clock, post_id, code = to_the_code()
    said = pair.receiver.poke_pair(post_id, refuse=True)
    assert said["did"] == "said_no" and said["contact"]["pair"] == {"state": "over", "started_by": "them", "code": None, "you": "no", "they": None, "name": None, "bound": None, "why": "refused_here"}
    assert said["note"] == "You said no, so the pairing is over and nobody was added. This contact takes no new one: a new pairing needs a new poke."
    (came,) = steps(pair.sender)
    assert came["taken"] == "refused" and came["note"] == "They said no, so the pairing is over and nobody is added. This contact takes no new one: a new pairing needs a new poke."
    assert len(notes(pair.sender, "pair_over")) == 1
    theirs = kept(pair.sender, post_id)
    assert (theirs["state"], theirs["why"], theirs["heard"]) == ("over", "refused_there", "no")

    # One pairing for each contact: asked again nothing is sent, the digits say nothing any more, and a new commitment is not taken.
    for runtime in (pair.sender, pair.receiver):
        again = runtime.poke_pair(post_id)
        assert again["did"] == "nothing" and again["contact"]["pair"]["state"] == "over"
        assert runtime.poke_pair(post_id, code=code, name="kari")["did"] == "nothing" and runtime.poke_pair(post_id, refuse=True)["did"] == "nothing"
    assert pair.sender.poke_pair(post_id)["note"] == "They said no, so the pairing is over and nobody was added. This contact takes no new one: a new pairing needs a new poke."
    assert steps(pair.sender) == [] and steps(pair.receiver) == []
    step_from(pair.sender, pair.receiver, id=post_id, step="commit", commit="ab" * 32)
    (late,) = steps(pair.receiver)
    assert late["taken"] == "over" and late["note"] == "The pairing with this contact is over, so this changes nothing."
    assert pair.sender.partners == [] and pair.receiver.partners == []
    assert pair.sender.contact_list()[0]["state"] == "open", "the contact goes on to its end, as a contact"


def test_digits_that_are_not_this_sides_say_nothing_and_the_right_ones_can_still_be_said():
    pair, clock, post_id, code = to_the_code()
    other = "%06d" % ((int(code) + 1) % 1000000)
    with pytest.raises(CodedValueError) as refused:
        pair.sender.poke_pair(post_id, code=other, name="kari")
    assert refused.value.error_code == "pair_code_differs"
    assert str(refused.value) == ("those are not the six digits this side shows, so nothing was said. If they were typed wrong, give them again. If the other side really shows other "
                                  "digits than this side, somebody may stand between you: aamio poke pair %s --no ends it, and nobody is added" % post_id)
    assert kept(pair.sender, post_id)["said"] is None and steps(pair.receiver) == [], "nothing was said, and nothing went"
    assert pair.sender.poke_pair(post_id, code=code, name="kari")["did"] == "said_yes"


def test_what_poke_pair_refuses_before_anything_is_begun():
    pair, clock, post_id = in_contact()
    knocker = pair.sender
    assert refusal(knocker.poke_pair, "0" * 32) == "contact_not_found"
    for bad in ("", 7, None, "x" * 257, "half \ud83d"):
        assert refusal(knocker.poke_pair, bad) == "invalid_pair", bad
    for bad in ("12345", "1234567", "abcdef", 123456, "12 34", ""):
        assert refusal(knocker.poke_pair, post_id, code=bad) == "invalid_pair", bad
    assert refusal(knocker.poke_pair, post_id, name="kari") == "invalid_pair", "a name is given with the code"
    assert refusal(knocker.poke_pair, post_id, refuse=True, code="123456") == "invalid_pair"
    assert refusal(knocker.poke_pair, post_id, refuse="yes") == "invalid_pair"
    assert refusal(knocker.poke_pair, post_id, refuse=True) == "pair_not_begun"
    assert refusal(knocker.poke_pair, post_id, code="123456") == "pair_no_code", "there are no digits before both numbers are out"
    assert "pair" not in on_disk(knocker)["contacts"][0] and steps(pair.receiver) == [], "and none of it began a pairing"
    knocker.poke_pair(post_id)
    assert refusal(knocker.poke_pair, post_id, code="123456") == "pair_no_code", "nor while this side waits for their number"
    assert taken(pair.receiver) == ["asked"] and refusal(pair.receiver.poke_pair, post_id, code="123456") == "pair_no_code"


def test_a_poke_that_has_not_been_answered_is_nobody_to_pair_with():
    pair = Pair("open")
    Clock(pair.sender, pair.receiver)
    post_id, sent = pair.invited()
    with pytest.raises(CodedValueError) as refused:
        pair.sender.poke_pair(post_id)
    assert refused.value.error_code == "pair_not_open" and "has not been answered yet" in str(refused.value)
    assert refusal(pair.receiver.poke_pair, post_id) == "contact_not_found", "and whoever received it holds no contact before it answers"


def test_the_name_of_the_partner_is_the_owners_and_never_takes_another_partners():
    pair, clock, post_id, code = to_the_code()
    answerer = pair.receiver
    other = Keys.generate().public
    answerer.partner_add("ola", other)
    for bad in ("Ola Nordmann", "x" * 33, "-ola", "ola!", "_ola"):
        assert refusal(answerer.poke_pair, post_id, code=code, name=bad) == "invalid_name", bad
    assert refusal(answerer.poke_pair, post_id, code=code, name="tab\there") == "invalid_name"
    assert refusal(answerer.poke_pair, post_id, code=code) == "pair_name_needed", "nothing names them here: no card, and no entry in the address book"
    with pytest.raises(CodedValueError) as taken_name:
        answerer.poke_pair(post_id, code=code, name="ola")
    assert taken_name.value.error_code == "pair_name_taken" and str(taken_name.value) == "ola is in the address book with another key, and a pairing never takes a name from a partner. Give another name"
    assert kept(answerer, post_id)["said"] is None and steps(pair.sender) == [], "none of them was a yes"
    assert answerer.poke_pair(post_id, code=code, name="K\u00e5re.2")["contact"]["pair"]["name"] == "K\u00e5re.2", "letters are letters in every alphabet"
    assert {p["name"]: p["key"] for p in answerer.partners} == {"ola": other}, "and nobody is added by one yes"


def fill(runtime):
    """The address book as full as it may be, of partners who are nobody here."""
    runtime.partners = [{"name": "p%d" % n, "key": Keys.generate().public} for n in range(MAX_PARTNERS)]


def test_a_full_address_book_is_said_before_the_yes_goes():
    pair, clock, post_id, code = to_the_code()
    answerer = pair.receiver
    fill(answerer)
    with pytest.raises(CodedValueError) as refused:
        answerer.poke_pair(post_id, code=code, name="ola")
    assert refused.value.error_code == "partners_full"
    assert str(refused.value) == ("the address book holds 100 partners, and an inbox names at most 100, so there is no room for this one and nothing was sent. "
                                  "Take out one you no longer need with aamio partner remove NAME, then do this again")
    assert refusal(answerer.poke_pair_name, post_id, "ola") == "partners_full", "an app that asks the user for the digits hears it before it asks"
    assert kept(answerer, post_id)["said"] is None and steps(pair.sender) == [], "so the other side writes no partner this one could not"
    # The key the contact is with is in the book already: the pairing adds nobody.
    answerer.partners[0] = {"name": "naboen", "key": pair.sender.keys.public}
    assert answerer.poke_pair(post_id, code=code)["contact"]["pair"]["name"] == "naboen"
    pair.sender.poke_pair(post_id, code=code, name="kari")
    assert taken(answerer) == ["agreed"] and kept(answerer, post_id)["state"] == "done" and len(answerer.partners) == 100


def test_an_address_book_that_filled_up_after_the_yes_is_said_and_the_partner_written_when_there_is_room():
    pair, clock, post_id, code = to_the_code()
    pair.receiver.poke_pair(post_id, code=code, name="ola")
    fill(pair.receiver)
    pair.sender.poke_pair(post_id, code=code, name="kari")
    assert taken(pair.receiver) == ["agreed"] and pair.receiver.partner_by_name("ola") is None
    (told,) = notes(pair.receiver, "pair_not_finished")
    assert told["what"] == ("Both of you have said yes in the pairing with the contact %s, and the partner could not be written: the address book holds 100 partners, and an inbox names at most 100, "
                            "so ola was not added. Take out one you no longer need with aamio partner remove NAME, then do this again. aamio poke pair %s tries again while the contact lives; "
                            "aamio partner add NAME KEY adds them by hand." % (post_id, post_id))
    pair.receiver.partner_remove("p0")
    assert pair.receiver.poke_pair(post_id)["contact"]["pair"]["state"] == "done" and pair.receiver.partner_by_name("ola")["key"] == pair.sender.keys.public


def carded(via=None, card_name="stue-tv", once=False):
    """Two in contact over a signed card: the receiver made it, and the sender knocked on it."""
    pair = Pair("open")
    clock = Clock(pair.sender, pair.receiver)
    made = pair.receiver.scope_new("stue")
    if via:
        for runtime in (pair.sender, pair.receiver):
            runtime.transport_service().manifests = lambda: {"lan": SimpleNamespace(medium="lan", __version__="0.0.0"), "radio": SimpleNamespace(medium="bt", __version__="0.0.0")}
        pair.receiver.transport_service().here_for_addons = lambda: [{"transport": "lan", "medium": "lan", "here": ["lan:192.0.2.7:47474"], "at": 0}]
    card = pair.receiver.scope_card("stue", card_name=card_name, via=via, once=once)
    sent = pair.sender.poke_send(card=card["card"], proof=card["proof"])
    post_id = sent["post"]["id"]
    pair.receive()
    pair.receiver.poke_answer(post_id, "Hei.")
    read_all(pair.sender)
    pair.sender.attention_taken()
    return pair, clock, post_id, card, made


def through(pair, post_id, names=("kari", "ola")):
    """The whole pairing, the sender first: what each side answered to its yes."""
    assert pair.sender.poke_pair(post_id)["did"] == "asked" and taken(pair.receiver) == ["asked"]
    assert pair.receiver.poke_pair(post_id)["did"] == "joined" and taken(pair.sender) == ["answered"]
    code = pair.sender.poke_pair(post_id)["contact"]["pair"]["code"]
    assert taken(pair.receiver) == ["code"]
    first = pair.sender.poke_pair(post_id, code=code, name=names[0])
    assert taken(pair.receiver) == ["heard_yes"]
    second = pair.receiver.poke_pair(post_id, code=code, name=names[1])
    assert taken(pair.sender) == ["agreed"]
    return first, second


def test_the_card_names_the_partner_when_the_owner_gives_no_name_and_a_partner_keeps_the_name_it_has():
    pair, clock, post_id, card, made = carded()
    pair.receiver.partner_add("gamle-ola", pair.sender.keys.public)
    first, second = through(pair, post_id, names=(None, None))
    assert first["contact"]["pair"]["name"] == "stue-tv", "the name on the card, which the one who made it chose"
    assert second["contact"]["pair"] == {"state": "done", "started_by": "them", "code": None, "you": "yes", "they": "yes", "name": "gamle-ola", "bound": None, "why": None}
    assert [p["name"] for p in pair.sender.partners] == ["stue-tv"] and [p["name"] for p in pair.receiver.partners] == ["gamle-ola"]


def test_the_medium_the_card_named_is_bound_when_both_machines_have_a_transport_for_it():
    pair, clock, post_id, card, made = carded(via=["lan", "internet"], card_name=None)
    assert pair.sender.contact_list()[0]["via"] == ["lan:192.0.2.7:47474", "internet"]
    first, second = through(pair, post_id)
    assert kept(pair.sender, post_id)["via"] == ["lan"], "the one who knocked offers what the card named, of what this machine has"
    assert kept(pair.receiver, post_id)["via"] == ["lan", "bt"] and kept(pair.receiver, post_id)["their_via"] == ["lan"], "and the other what its machine has, by transport name"
    assert second["contact"]["pair"]["bound"] == "lan"
    assert second["note"] == "ola is your partner now, in the address book, bound to lan: messages to them go over it, and aamio transport unbind takes that back. The contact ends at its time, and the partner stays."
    (told,) = notes(pair.sender, "pair_done")
    assert told["what"] == "The contact %s is your partner now, as kari in the address book, bound to lan: messages to them go over it, and aamio transport unbind takes that back." % post_id
    theirs, ours = pair.sender.transport_service().config, pair.receiver.transport_service().config
    assert theirs.routes(pair.receiver.keys.public) == [{"transport": "lan", "profile": "sealed"}] and ours.routes(pair.sender.keys.public) == [{"transport": "lan", "profile": "sealed"}]
    assert theirs.addresses()[pair.receiver.keys.public]["lan"]["address"] == "lan:192.0.2.7:47474", "the one who knocked has where the card said its owner is reached"
    assert pair.sender.keys.public not in ours.addresses(), "and the other side learns it from the first envelope that comes"
    assert kept(pair.sender, post_id)["bound"] == "lan" and pair.sender.poke_list()["contacts"][0]["pair"]["bound"] == "lan"


def test_a_medium_only_one_of_them_has_is_not_bound_and_the_partners_go_over_the_internet():
    pair, clock, post_id, card, made = carded(via=["lan"], card_name=None)
    pair.sender.transport_service().manifests = lambda: {"radio": SimpleNamespace(medium="bt", __version__="0.0.0")}
    first, second = through(pair, post_id)
    assert kept(pair.sender, post_id)["via"] == [] and second["contact"]["pair"]["bound"] is None
    assert pair.sender.transport_service().config.bindings() == {} and pair.receiver.transport_service().config.bindings() == {}
    assert [p["name"] for p in pair.sender.partners] == ["kari"] and [p["name"] for p in pair.receiver.partners] == ["ola"]


def test_a_transport_that_cannot_be_bound_costs_the_binding_and_never_the_partner():
    pair, clock, post_id, card, made = carded(via=["lan"], card_name=None)

    def broken(*args, **kwargs):
        raise CodedRuntimeError("not_saved", "bindings.json could not be replaced")

    pair.receiver.transport_service().config.bind = broken
    first, second = through(pair, post_id)
    assert second["contact"]["pair"]["state"] == "done" and second["contact"]["pair"]["bound"] is None and [p["name"] for p in pair.receiver.partners] == ["ola"]
    (told,) = notes(pair.receiver, "pair_done")
    assert told["what"] == ("The contact %s is your partner now, as ola in the address book. ola could not be bound to lan (bindings.json could not be replaced), so messages to them "
                            "go over the internet: aamio transport bind ola lan binds it by hand." % post_id)


def test_a_number_that_is_not_the_one_locked_ends_the_pairing_and_nobody_is_added():
    pair, clock, post_id = in_contact()
    knocker, other = pair.sender, pair.receiver
    # The other side locks one number and shows another: what a side does that wants the digits to come out its way.
    step_from(other, knocker, id=post_id, step="commit", commit=pair_commitment(post_id, other.keys.public, knocker.keys.public, "11" * 16))
    assert taken(knocker) == ["asked"] and knocker.poke_pair(post_id)["did"] == "joined"
    step_from(other, knocker, id=post_id, step="reveal", number="22" * 16)
    (came,) = steps(knocker)
    assert came["taken"] == "mismatch" and came["note"] == ("The number they showed is not the one they locked at the start, so the pairing is over and nobody is added. "
                                                            "This contact takes no new one.")
    held = kept(knocker, post_id)
    assert (held["state"], held["why"], held["code"], held["theirs"]) == ("over", "reveal_mismatch", None, None) and len(notes(knocker, "pair_over")) == 1
    assert knocker.poke_pair(post_id)["note"].startswith("The number they showed is not the one they locked at the start, so the pairing is over and nobody was added.")
    step_from(other, knocker, id=post_id, step="reveal", number="11" * 16)
    assert taken(knocker) == ["over"] and kept(knocker, post_id)["state"] == "over", "and the number it did lock comes too late"
    assert knocker.partners == []


def test_a_step_sent_again_with_other_content_ends_the_pairing_and_the_same_again_changes_nothing():
    pair, clock, post_id = in_contact()
    knocker, other = pair.sender, pair.receiver
    commit = pair_commitment(post_id, other.keys.public, knocker.keys.public, "11" * 16)
    step_from(other, knocker, id=post_id, step="commit", commit=commit)
    step_from(other, knocker, id=post_id, step="commit", commit=commit)
    (first, again) = steps(knocker)
    assert (first["taken"], again["taken"], again["note"]) == ("asked", "same", "This step came before, and changes nothing.")
    step_from(other, knocker, id=post_id, step="commit", commit="ab" * 32)
    (came,) = steps(knocker)
    assert came["taken"] == "changed" and kept(knocker, post_id)["why"] == "changed" and len(notes(knocker, "pair_over")) == 1

    # And the side that started: it takes the first number, and a second one that differs ends it.
    pair, clock, post_id = in_contact()
    knocker, other = pair.sender, pair.receiver
    knocker.poke_pair(post_id)
    step_from(other, knocker, id=post_id, step="number", number="33" * 16)
    step_from(other, knocker, id=post_id, step="number", number="33" * 16)
    assert taken(knocker) == ["answered", "same"] and kept(knocker, post_id)["theirs"] == "33" * 16
    step_from(other, knocker, id=post_id, step="number", number="44" * 16)
    assert taken(knocker) == ["changed"] and kept(knocker, post_id)["state"] == "over"
    assert knocker.poke_pair(post_id)["note"].startswith("They sent a step again with other content than the first time")


def test_a_step_that_cannot_follow_changes_nothing():
    pair, clock, post_id = in_contact()
    knocker, other = pair.sender, pair.receiver
    for step in ({"step": "number", "number": "33" * 16}, {"step": "reveal", "number": "33" * 16}, {"step": "yes", "via": []}, {"step": "no"}):
        step_from(other, knocker, id=post_id, **step)
    assert taken(knocker) == ["unexpected"] * 4 and "pair" not in on_disk(knocker)["contacts"][0], "with no pairing begun here, only a commitment begins one"
    knocker.poke_pair(post_id)
    for step in ({"step": "reveal", "number": "33" * 16}, {"step": "yes", "via": []}):
        step_from(other, knocker, id=post_id, **step)
    (first, second) = steps(knocker)
    assert first["taken"] == second["taken"] == "unexpected" and first["note"] == "This step cannot follow where the pairing stands here, so it changes nothing."
    assert kept(knocker, post_id)["state"] == "invited" and kept(knocker, post_id)["heard"] is None, "a yes before this side's number is out is a yes to nothing"


def test_only_a_sealed_step_from_the_contacts_key_for_a_live_contact_is_taken():
    pair, clock, post_id = in_contact()
    knocker, other = pair.sender, pair.receiver
    commit = pair_commitment(post_id, other.keys.public, knocker.keys.public, "11" * 16)
    stranger = clock.hold(runtime_for(pair.service, "stranger"))
    step_from(stranger, knocker, id=post_id, step="commit", commit=commit)
    step_from(other, knocker, id="a" * 20, step="commit", commit=commit)
    direct(other, knocker, {"data": {"aamio_pair": {"v": 2, "id": post_id, "step": "commit", "commit": commit}}}, channel="board")
    direct(other, knocker, {"data": {"aamio_pair": "commit"}}, channel="board")
    direct(other, knocker, {"data": {"aamio_pair": {"v": 1, "id": post_id, "step": "commit", "commit": "zz"}}}, channel="board")
    target = knocker.channels["board"].w
    readable = json.dumps({"data": {"aamio_pair": {"v": 1, "id": post_id, "step": "commit", "commit": commit}}})
    assert other.client.post(target, readable, other.keys.public, other.keys.sign(thread_signing_input(target, readable)), "application/json")[0] == 201
    assert steps(knocker) == [
        {"id": post_id, "step": "commit", "taken": "not_the_contact", "note": "It is not from the key the contact it names is with, so it changes nothing."},
        {"id": "a" * 20, "step": "commit", "taken": "no_contact", "note": "It names no live contact of this home, so it changes nothing."},
        {"id": post_id, "step": "commit", "taken": "not_read", "note": "Not a step of a pairing this version reads (not_this_version), so it changes nothing."},
        {"id": None, "step": None, "taken": "not_read", "note": "Not a step of a pairing this version reads (not_an_object), so it changes nothing."},
        {"id": post_id, "step": "commit", "taken": "not_read", "note": "Not a step of a pairing this version reads (invalid_commit), so it changes nothing."},
        {"id": post_id, "step": "commit", "taken": "not_sealed", "note": "A step of a pairing is taken only sealed, and this one was not, so it changes nothing."},
    ]
    assert "pair" not in on_disk(knocker)["contacts"][0] and notes(knocker, "pair_asked") == []

    # The same bytes twice are one step: the second is a replay, whatever it carries.
    body = json.dumps({"data": {"aamio_pair": {"v": 1, "id": post_id, "step": "commit", "commit": commit}}}).encode("utf-8")
    envelope = other.keys.seal(knocker.keys.public, body)
    for _ in range(2):
        assert other.client.post(target, envelope, other.keys.public, other.keys.sign(thread_signing_input(target, envelope)))[0] == 201
    (first, second) = steps(knocker)
    assert (first["taken"], second["taken"], second["note"]) == ("asked", "replay", "These bytes came before, so they change nothing.")


def test_when_the_contact_ends_its_pairing_ends_with_it_and_nobody_is_added():
    pair, clock, post_id, code = to_the_code()
    assert pair.sender.poke_pair(post_id, code=code, name="kari")["did"] == "said_yes"
    clock.pass_(3600)
    assert taken(pair.receiver) == ["no_contact"], "the yes comes to a home whose contact is over"
    assert refusal(pair.receiver.poke_pair, post_id, code=code, name="ola") == "contact_not_found"
    assert refusal(pair.sender.poke_pair, post_id) == "contact_not_found"
    assert pair.sender.partners == [] and pair.receiver.partners == []
    for runtime in (pair.sender, pair.receiver):
        assert on_disk(runtime) == {"version": 1, "contacts": []}, "and nothing is left of the numbers"


def test_every_step_can_be_the_work_of_another_process():
    pair, clock, post_id = in_contact()

    def next_process(runtime):
        return clock.hold(restarted(pair.service, runtime))

    pair.sender.poke_pair(post_id)
    pair.sender = next_process(pair.sender)
    assert taken(pair.receiver) == ["asked"]
    pair.receiver = next_process(pair.receiver)
    assert pair.receiver.poke_pair(post_id)["did"] == "joined"
    pair.receiver = next_process(pair.receiver)
    assert taken(pair.sender) == ["answered"]
    pair.sender = next_process(pair.sender)
    code = pair.sender.poke_pair(post_id)["contact"]["pair"]["code"]
    pair.sender = next_process(pair.sender)
    assert pair.sender.poke_pair(post_id)["contact"]["pair"]["code"] == code, "the next process shows the same six digits"
    assert taken(pair.receiver) == ["code"]
    pair.receiver = next_process(pair.receiver)
    assert pair.sender.poke_pair(post_id, code=code, name="kari")["did"] == "said_yes"
    pair.sender = next_process(pair.sender)
    assert taken(pair.receiver) == ["heard_yes"]
    pair.receiver = next_process(pair.receiver)
    assert pair.receiver.poke_pair(post_id, code=code, name="ola")["contact"]["pair"]["state"] == "done"
    assert taken(pair.sender) == ["agreed"]
    pair.sender = next_process(pair.sender)
    assert [p["name"] for p in pair.sender.partner_list()] == ["kari"] and pair.sender.poke_list()["contacts"][0]["pair"]["state"] == "done"


def test_a_pairing_that_cannot_be_written_down_is_not_begun_and_nothing_is_sent():
    pair, clock, post_id = in_contact()
    blocked = os.path.join(pair.sender.home, "contacts.json.tmp")
    os.mkdir(blocked)
    with pytest.raises(CodedRuntimeError) as refused:
        pair.sender.poke_pair(post_id)
    assert refused.value.error_code == "not_saved" and "so nothing was sent and the pairing is as it was" in str(refused.value)
    assert steps(pair.receiver) == [] and "pair" not in pair.sender.contacts[0], "on the command line the next command would know nothing of the number"
    os.rmdir(blocked)
    assert pair.sender.poke_pair(post_id)["did"] == "asked" and taken(pair.receiver) == ["asked"]
    # A step of the other side's that cannot be written down is not taken: the read stops before it and says why, and
    # the next read takes it, of this process or the next. Taken in memory alone, it was lost to the next process,
    # since its bytes were a replay from then on (a review of 12 December 2026).
    blocked = os.path.join(pair.receiver.home, "contacts.json.tmp")
    os.mkdir(blocked)
    step_from(pair.sender, pair.receiver, id=post_id, step="no")
    assert taken(pair.receiver) == [] and pair.receiver.contact_list()[0]["pair"]["state"] == "asked"
    assert [one["state"] for one in pair.receiver.attention_taken()].count("contact_unsaved") == 1
    assert taken(pair.receiver) == [], "held back as long as it cannot be written"
    os.rmdir(blocked)
    pair.receiver = clock.hold(restarted(pair.service, pair.receiver))
    assert taken(pair.receiver) == ["refused"] and pair.receiver.contact_list()[0]["pair"]["state"] == "over"


def test_a_step_that_could_not_be_delivered_is_in_the_outbox_and_goes_again_as_the_same_bytes():
    pair, clock, post_id = in_contact()
    real = answer_with(pair.sender, 0, stored=False)
    with pytest.raises(SendFailed) as failed:
        pair.sender.poke_pair(post_id)
    pair.sender.client.post = real
    held = kept(pair.sender, post_id)
    assert (held["state"], held["out"]) == ("invited", {"step": "commit", "id": failed.value.message_id}), "the number is locked, and the step is in the outbox"
    assert pair.sender.poke_list()["contacts"][0]["pair"]["state"] == "invited"
    again = pair.sender.poke_pair(post_id)
    assert again["did"] == "sent_again" and "outbox" not in again, "the next poke pair sends the same bytes again"
    assert kept(pair.sender, post_id)["commit"] == held["commit"] and kept(pair.sender, post_id)["out"]["id"] == failed.value.message_id, "no second commitment is made"
    assert taken(pair.receiver) == ["asked"] and pair.sender.poke_pair(post_id)["did"] == "nothing"


def test_a_step_written_down_that_never_left_goes_at_the_next_call():
    # The process ended between the two: the number is locked and written down, and no message was made.
    pair, clock, post_id = in_contact()
    real = pair.sender._send

    def ended(*args, **kwargs):
        raise KeyboardInterrupt()

    pair.sender._send = ended
    with pytest.raises(KeyboardInterrupt):
        pair.sender.poke_pair(post_id)
    pair.sender._send = real
    held = kept(pair.sender, post_id)
    assert (held["state"], held["out"]) == ("invited", {"step": "commit", "id": None}) and steps(pair.receiver) == []
    again = pair.sender.poke_pair(post_id)
    assert again["did"] == "sent_again" and kept(pair.sender, post_id)["commit"] == held["commit"] and kept(pair.sender, post_id)["out"]["id"] is not None
    (came,) = steps(pair.receiver)
    assert came["taken"] == "asked" and kept(pair.receiver, post_id)["commit"] == held["commit"], "the same commitment, over the number that was locked"
    assert pair.sender.poke_pair(post_id)["did"] == "nothing"


def test_the_partner_is_not_written_before_this_sides_yes_has_left():
    pair, clock, post_id, code = to_the_code()
    sender, receiver = pair.sender, pair.receiver
    sender.poke_pair(post_id, code=code, name="kari")
    assert taken(receiver) == ["heard_yes"]

    def away(*given, **more):
        raise OSError("the network is away")

    receiver._send = away
    with pytest.raises(OSError):
        receiver.poke_pair(post_id, code=code, name="ola")
    held = kept(receiver, post_id)
    assert held["state"] == "agreed" and held["said"] == "yes" and held["out"] == {"step": "yes", "id": None}
    assert taken(receiver) == [] and receiver.partner_list() == [] and kept(receiver, post_id)["state"] == "agreed", "a read does not write a partner the other side has heard no yes for"
    assert taken(sender) == [] and sender.partner_list() == []
    pair.receiver = receiver = clock.hold(restarted(pair.service, receiver))
    assert taken(receiver) == [] and receiver.partner_list() == [] and receiver.poke_list()["contacts"][0]["pair"]["state"] == "agreed", "nor does another process"
    again = receiver.poke_pair(post_id)
    assert again["did"] == "sent_again" and again["contact"]["pair"]["state"] == "done" and [p["name"] for p in receiver.partner_list()] == ["ola"]
    assert kept(receiver, post_id)["out"]["id"] is not None
    assert taken(sender) == ["agreed"] and [p["name"] for p in sender.partner_list()] == ["kari"], "the yes goes at the next call, and both become partners"


def test_a_partner_that_could_not_be_written_is_written_by_the_next_finish():
    pair, clock, post_id, code = to_the_code()
    pair.sender.poke_pair(post_id, code=code, name="kari")
    assert taken(pair.receiver) == ["heard_yes"]
    blocked = os.path.join(pair.receiver.home, "partners.json.tmp")
    os.mkdir(blocked)
    said = pair.receiver.poke_pair(post_id, code=code, name="ola")
    assert said["did"] == "said_yes" and said["contact"]["pair"]["state"] == "agreed" and pair.receiver.partners == []
    assert said["note"] == "Both of you have said yes, and ola is written as your partner at the next read, or at aamio poke pair %s." % post_id
    (told,) = notes(pair.receiver, "pair_not_finished")
    assert told["what"].startswith("Both of you have said yes in the pairing with the contact %s, and the partner could not be written: partners.json could not be written" % post_id)
    assert told["what"].endswith("aamio poke pair %s tries again while the contact lives; aamio partner add NAME KEY adds them by hand." % post_id)
    os.rmdir(blocked)
    assert pair.receiver.poke_pair(post_id)["contact"]["pair"]["state"] == "done" and [p["name"] for p in pair.receiver.partners] == ["ola"]
    assert taken(pair.sender) == ["agreed"] and [p["name"] for p in pair.sender.partners] == ["kari"]


def test_a_partner_added_by_hand_meanwhile_keeps_the_name_the_owner_gave_it():
    pair, clock, post_id, code = to_the_code()
    pair.receiver.poke_pair(post_id, code=code, name="ola")
    # Before their yes is read, the owner adds them by hand under another name, and gives the name said with the yes to somebody else.
    pair.sender.poke_pair(post_id, code=code, name="kari")
    pair.receiver.partner_add("naboen", pair.sender.keys.public)
    pair.receiver.partner_add("ola", Keys.generate().public)
    assert taken(pair.receiver) == ["agreed"]
    assert sorted(p["name"] for p in pair.receiver.partners) == ["naboen", "ola"] and kept(pair.receiver, post_id)["name"] == "naboen"
    assert pair.receiver.partner_by_key(pair.sender.keys.public)["name"] == "naboen"


# ------------------------------------------------------------------------------------ a door for one invitation

def test_a_door_made_for_one_invitation_is_taken_out_when_a_pairing_is_done_through_it():
    pair, clock, post_id, card, made = carded(once=True)
    assert card["once"] is True and card["door_until"] == card["expires_at"] + 3600
    assert card["note"].endswith("The scope is a door for this one invitation: every need in it is a poke for you, and it is taken out of this home, with its key, "
                                 "when a pairing has been done through it, or an hour after the card has ended.")
    held = pair.receiver._scope_named("stue")
    assert held["once"] == card["expires_at"] and pair.receiver.poke_list()["doors"] == ["stue"], "it is a door from the card on"
    # The door of another invitation, which nobody has knocked on.
    pair.receiver.scope_new("kontor")
    assert pair.receiver.scope_card("kontor", once=True)["once"] is True and pair.receiver.poke_list()["doors"] == ["stue", "kontor"]
    through(pair, post_id)
    assert [one["name"] for one in pair.receiver.scope_list()] == ["kontor"] and pair.receiver.poke_list()["doors"] == ["kontor"], "the door has served, and the door of another invitation stays"
    assert "stue" not in open(os.path.join(pair.receiver.home, "scopes.json"), encoding="utf-8").read(), "and its key is gone with it"
    assert [p["name"] for p in pair.receiver.partners] == ["ola"]


def test_a_door_made_for_one_invitation_goes_an_hour_after_its_card_has_ended(monkeypatch):
    pair = Pair("open")
    receiver = pair.receiver
    Clock(pair.sender, receiver)
    receiver.scope_new("stue")
    receiver.scope_new("kontor")
    receiver.scope_new("verksted")
    now = [1797000000]
    monkeypatch.setattr("aamio.runtime.time.time", lambda: now[0])
    card = receiver.scope_card("stue", valid_for=600, once=True)
    receiver.scope_card("kontor", valid_for=600)
    assert card["expires_at"] == now[0] + 600 and card["door_until"] == now[0] + 4200
    later = receiver.scope_card("stue", valid_for=60, once=True)
    assert later["door_until"] == now[0] + 4200, "of two cards for the door, the later end counts"
    now[0] += 4199
    assert receiver.poke_list()["doors"] == ["stue"]
    assert sorted(one["name"] for one in receiver.scope_list()) == ["kontor", "stue", "verksted"], "a poke sent with the card as it ended can still be on the board"
    now[0] += 1
    assert receiver.poke_list()["doors"] == [] and sorted(one["name"] for one in receiver.scope_list()) == ["kontor", "verksted"]
    assert "once" not in receiver._scope_named("kontor"), "a scope whose card was not made for one invitation stays"


def test_a_door_that_stays_is_not_made_a_door_for_one_invitation():
    pair = Pair("open")
    receiver = pair.receiver
    receiver.scope_new("stue")
    receiver.poke_door("stue")
    with pytest.raises(CodedValueError) as stopped:
        receiver.scope_card("stue", once=True)
    assert stopped.value.error_code == "scope_is_a_door" and str(stopped.value) == (
        "stue is a door already, one that stays, and a door for one invitation is taken out of this home, with its key, when the invitation is over. Make a scope for the invitation with aamio scope new NAME (aamio_scope_new), and its card with aamio scope card NAME --once")
    assert "once" not in receiver._scope_named("stue") and receiver.poke_list()["doors"] == ["stue"], "the door stays, and is no door for one invitation"
    assert "once" not in receiver.scope_card("stue"), "a card of the usual kind is made for it as before"
    receiver.scope_new("invitasjon")
    assert receiver.scope_card("invitasjon", once=True)["once"] is True and receiver.scope_card("invitasjon", once=True)["once"] is True, "a door for one invitation gets a card more"
    assert receiver.poke_list()["doors"] == ["stue", "invitasjon"]


def test_a_scope_is_made_a_door_for_one_invitation_only_as_it_should_be():
    pair = Pair("open")
    receiver = pair.receiver
    receiver.scope_new("stue")
    assert refusal(receiver.scope_card, "stue", once="yes") == "invalid_once" and refusal(receiver.scope_card, "stue", once=1) == "invalid_once"
    plain = receiver.scope_card("stue")
    assert "once" not in plain and "door_until" not in plain and "once" not in receiver._scope_named("stue") and receiver.poke_list()["doors"] == []
    assert list(plain) == ["scope", "card", "proof", "key", "bytes", "expires_at", "note"]
    made = receiver.scope_card("stue", once=True)
    assert list(made) == ["scope", "card", "proof", "key", "bytes", "expires_at", "once", "door_until", "note"]


# ----------------------------------------------------------------------------------------- a new partner's name

@pytest.mark.parametrize("name, fits", [
    ("ola", True), ("Ola", True), ("o", True), ("7", True), ("arctic-freight", True), ("ola.nordmann_2", True), ("K\u00e5re", True), ("\u00c5se", True), ("\u5c71\u7530", True),
    ("x" * 32, True), ("x" * 33, False), ("", False), ("Ola Nordmann", False), ("-ola", False), (".ola", False), ("_ola", False), ("ola!", False), ("ola/kari", False),
    ("o'hara", False), ("ola\n", False), ("e\u0301", False), ("\U0001f600", False),
])
def test_a_new_partners_name_is_32_letters_digits_dots_dashes_and_underscores(name, fits):
    pair = Pair("open")
    key = Keys.generate().public
    if fits:
        assert pair.sender.partner_add(name, key)["partner"] == name and [p["name"] for p in pair.sender.partners] == [name]
    else:
        with pytest.raises(CodedValueError) as refused:
            pair.sender.partner_add(name, key)
        assert refused.value.error_code == "invalid_name" and pair.sender.partners == []
        if name and len(name) <= 64 and "\n" not in name:
            assert str(refused.value) == ("a new partner's name is 1 to 32 letters, digits, dots, dashes and underscores, starting with a letter or a digit. "
                                          "A name that is in the address book already stays as it is, and is given exactly to replace its key")


def test_a_name_that_is_in_the_address_book_already_stays_as_it_is():
    pair = Pair("open")
    runtime = pair.sender
    first, second = Keys.generate().public, Keys.generate().public
    # As an earlier version wrote it: a name with a space, and one of 64 characters.
    runtime._save_partners([{"name": "Ola Nordmann", "key": first}, {"name": "x" * 64, "key": second}])
    replaced = Keys.generate().public
    assert runtime.partner_add("Ola Nordmann", replaced)["partner"] == "Ola Nordmann", "given exactly, its key is replaced as before"
    assert {p["name"]: p["key"] for p in runtime.partners} == {"Ola Nordmann": replaced, "x" * 64: second}
    assert refusal(runtime.partner_add, "ola nordmann", Keys.generate().public) == "invalid_name", "another name, as far as the book goes"
    assert runtime.partner_remove("Ola Nordmann")["known"] is True and refusal(runtime.partner_add, "Ola Nordmann", first) == "invalid_name"


# ------------------------------------------------------------------------------------------------------- MCP

MODERN = "2026-07-28"
FORM = {"elicitation": {"form": {}}}


class Asked:
    """The user at the app: the questions this server put, and what the user answered to each."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.questions = []

    def __call__(self, question, about, tool_name=None, key=None, held=mcp_server.NO_HOLD, again=False, **more):
        self.questions.append((question, about, tool_name, key, more))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer if held is mcp_server.NO_HOLD else (answer, held)


def called(runtime, arguments, ask=None):
    reply = mcp_server.dispatch(runtime, "aamio_poke_pair", arguments, ask=ask)
    return reply["isError"], json.loads(reply["content"][0]["text"])


def test_over_mcp_the_steps_are_the_models_and_the_digits_and_the_yes_are_the_users():
    pair, clock, post_id = in_contact()
    knocker, answerer = pair.sender, pair.receiver
    nobody = Asked()
    wrong, said = called(knocker, {"id": post_id}, nobody)
    assert wrong is False and said["did"] == "asked" and said["contact"]["pair"]["state"] == "invited"
    assert said["note"] == "You asked to become partners. Nothing more happens until they join: a read brings their number in, and aamio_poke_pair with id %s then shows the six digits." % post_id
    assert taken(answerer) == ["asked"]
    assert called(answerer, {"id": post_id}, nobody)[1]["did"] == "joined" and taken(knocker) == ["answered"]
    assert nobody.questions == [], "no step asks the user anything"

    # The digits are known: the call shows this side's to the user, and asks for the other side's.
    user = Asked({"action": "accept", "content": {"code": "000000"}})
    wrong, said = called(knocker, {"id": post_id, "name": "kari"}, user)
    code = kept(knocker, post_id)["code"]
    if code == "000000":
        pytest.skip("one in a million: the digits are the ones this test gives as wrong")
    ((question, about, tool_name, key, more),) = user.questions
    assert (about, tool_name, key, more) == (post_id, "aamio_poke_pair", mcp_server.PAIR_QUESTION, {})
    assert question["requestedSchema"] == {"type": "object", "required": ["code"], "properties": {"code": {
        "type": "string", "title": "The six digits the other side shows", "description": "six digits, as the other side shows them", "minLength": 6, "maxLength": 7}}}
    assert "default" not in question["requestedSchema"]["properties"]["code"], "the digits are never filled in for the user"
    assert question["message"].startswith("Your agent asks to make the contact %s, the key with prefix %s, your aamio partner under the name kari." % (post_id, answerer.keys.hash[:8]))
    assert "This side shows the six digits %s." % code in question["message"] and "never from this agent or in a message" in question["message"]
    assert wrong is True and said["error_code"] == "pair_code_differs" and said["error"] == "the digits the user gave are not the six this side shows, so nothing was said"
    assert kept(knocker, post_id)["said"] is None and knocker.partners == []

    user = Asked({"action": "accept", "content": {"code": code[:3] + " " + code[3:]}})
    wrong, said = called(knocker, {"id": post_id, "name": "kari"}, user)
    assert wrong is False and said["did"] == "said_yes" and said["contact"]["pair"]["you"] == "yes" and knocker.partners == []
    waiting = Asked({"action": "accept", "content": {"code": code}})
    wrong, said = called(knocker, {"id": post_id, "name": "kari"}, waiting)
    assert wrong is False and said["did"] == "nothing" and said["contact"]["pair"]["you"] == "yes" and waiting.questions == [], "the yes is said once: while theirs is awaited, the call made again asks nothing"
    assert taken(answerer) == ["code", "heard_yes"]
    wrong, said = called(answerer, {"id": post_id, "name": "ola"}, Asked({"action": "accept", "content": {"code": code}}))
    assert wrong is False and said["contact"]["pair"]["state"] == "done" and [p["name"] for p in answerer.partners] == ["ola"]
    assert taken(knocker) == ["agreed"] and [p["name"] for p in knocker.partners] == ["kari"]


def test_over_mcp_no_digits_no_yes_and_no_no_are_taken_from_the_model():
    pair, clock, post_id, code = to_the_code()
    for given in ({"code": code}, {"refuse": True}, {"yes": True}, {"code": code, "name": "kari"}):
        user = Asked()
        wrong, said = called(pair.sender, dict({"id": post_id}, **given), user)
        assert wrong is True and said["error"].startswith("aamio_poke_pair takes an id and a name and nothing else, and was given ") and said["given"] == sorted(given if "name" not in given else ["code"])
        assert "come from the user, in the question this server puts to them, never from the conversation" in said["fix"] and user.questions == []
    assert kept(pair.sender, post_id)["said"] is None, "and none of it was a word of the user's"
    for bad in ("Ola Nordmann", "x" * 33, 7, ""):
        wrong, said = called(pair.sender, {"id": post_id, "name": bad}, Asked())
        assert wrong is True and said["error"].startswith("name must be 1 to 32 letters") and said["given"] == bad
    assert called(pair.sender, {"name": "kari"}, Asked())[1]["error_code"] == "invalid_pair"
    tool = {one["name"]: one for one in mcp_server.tools()}["aamio_poke_pair"]
    assert list(tool["inputSchema"]["properties"]) == ["id", "name"] and tool["inputSchema"]["required"] == ["id"]
    assert tool["annotations"]["readOnlyHint"] is False and tool["annotations"]["destructiveHint"] is True
    assert "this tool takes no digits, no yes and no no from you" in tool["description"]


def test_over_mcp_declining_is_the_users_no_and_closing_the_question_says_nothing():
    pair, clock, post_id, code = to_the_code()
    wrong, said = called(pair.sender, {"id": post_id, "name": "kari"}, Asked({"action": "cancel"}))
    assert wrong is False and said["action"] == "cancel" and said["contact"]["pair"]["state"] == "code" and said["contact"]["pair"]["you"] is None
    assert said["note"] == "The user closed the question without answering, so nothing was said. Call aamio_poke_pair again when they are ready, while the contact lives."
    assert steps(pair.receiver) == []
    for answer in ({"action": "accept", "content": {"code": "12345"}}, {"action": "accept", "content": {}}, {"action": "accept", "content": {"code": 123456}}):
        wrong, said = called(pair.sender, {"id": post_id, "name": "kari"}, Asked(answer))
        assert wrong is True and said["error"] == "what the user gave is not six digits, so nothing was said" and kept(pair.sender, post_id)["said"] is None
    wrong, said = called(pair.sender, {"id": post_id, "name": "kari"}, Asked({"action": "decline"}))
    assert wrong is False and said["action"] == "decline" and said["did"] == "said_no" and said["contact"]["pair"]["why"] == "refused_here"
    assert taken(pair.receiver) == ["refused"] and pair.sender.partners == []
    after = Asked()
    wrong, said = called(pair.sender, {"id": post_id, "name": "kari"}, after)
    assert said["contact"]["pair"]["state"] == "over" and after.questions == [], "a pairing that is over asks the user nothing"


def test_over_mcp_an_app_that_cannot_show_the_question_gets_the_command_lines_way():
    pair, clock, post_id, code = to_the_code()
    wrong, said = called(pair.sender, {"id": post_id, "name": "kari"}, None)
    assert wrong is True and said["error_code"] == "no_dialog" and said["contact"]["pair"]["code"] == code
    assert said["error"] == "this app did not say it can show the user a form (the elicitation capability of MCP), so the user was not asked and nothing was said for them"
    assert said["by_hand"]["command"].endswith("poke pair %s --code DIGITS --name kari" % post_id) and pair.sender.home in said["by_hand"]["command"]
    assert "with the six digits the other side shows in place of DIGITS" in said["fix"] and kept(pair.sender, post_id)["said"] is None
    wrong, said = called(pair.sender, {"id": post_id, "name": "kari"}, Asked(mcp_server.NoDialog("the app answered the question with an error: no")))
    assert wrong is True and said["error_code"] == "no_dialog" and said["error"] == "the app answered the question with an error: no, so nothing was said for the user"
    # The steps before the digits need no question, so they are done whatever the app can show.
    pair, clock, post_id = in_contact()
    wrong, said = called(pair.sender, {"id": post_id}, None)
    assert (wrong, said["did"]) == (False, "asked") and kept(pair.sender, post_id)["state"] == "invited"
    # With no name to call them, the user is not asked: the name is in the question.
    pair, clock, post_id, code = to_the_code()
    user = Asked()
    wrong, said = called(pair.receiver, {"id": post_id}, user)
    assert wrong is True and said["error_code"] == "pair_name_needed" and user.questions == []


def request(params, capabilities=FORM, rid=1):
    params = dict(params)
    params["_meta"] = {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientInfo": {"name": "check", "version": "1"},
                       "io.modelcontextprotocol/clientCapabilities": capabilities}
    return {"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": params}


def test_over_2026_07_28_the_call_answers_with_the_question_and_the_call_made_again_carries_the_users_digits():
    pair, clock, post_id, code = to_the_code()
    call = {"name": "aamio_poke_pair", "arguments": {"id": post_id, "name": "kari"}}
    asked = mcp_server.handle(pair.sender, request(call))["result"]
    assert asked["resultType"] == "input_required" and set(asked) == {"resultType", "inputRequests", "requestState"}
    question = asked["inputRequests"][mcp_server.PAIR_QUESTION]
    assert question["method"] == "elicitation/create" and question["params"]["mode"] == "form" and "This side shows the six digits %s." % code in question["params"]["message"]
    assert kept(pair.sender, post_id)["said"] is None, "nothing is said by asking"
    answered = dict(call, inputResponses={mcp_server.PAIR_QUESTION: {"action": "accept", "content": {"code": code}}}, requestState=asked["requestState"])
    done = mcp_server.handle(pair.sender, request(answered, rid=2))["result"]
    assert done["resultType"] == "complete" and done["isError"] is False and done["structuredContent"]["did"] == "said_yes"
    assert kept(pair.sender, post_id)["said"] == "yes" and taken(pair.receiver) == ["heard_yes"]
    # The answer is taken once, and an answer with no question of this server's is no word of the user's.
    again = mcp_server.handle(pair.sender, request(answered, rid=3))["result"]
    assert again["isError"] is False and again["structuredContent"]["did"] == "nothing", "the yes is said, so the call made again asks nothing and says where it stands"
    forged = dict({"name": "aamio_poke_pair", "arguments": {"id": post_id, "name": "ola"}}, inputResponses={mcp_server.PAIR_QUESTION: {"action": "accept", "content": {"code": code}}}, requestState="e30.0000")
    refused = mcp_server.handle(pair.receiver, request(forged, rid=4))["result"]
    assert refused["isError"] is True and refused["structuredContent"]["error_code"] == "no_dialog" and kept(pair.receiver, post_id)["said"] is None
    # An app that says it shows no form is not asked.
    plain = mcp_server.handle(pair.receiver, request({"name": "aamio_poke_pair", "arguments": {"id": post_id, "name": "ola"}}, capabilities={}, rid=5))["result"]
    assert plain["isError"] is True and plain["structuredContent"]["error_code"] == "no_dialog" and "by_hand" in plain["structuredContent"]


def test_over_mcp_no_door_is_made_for_one_invitation():
    # A door is the owner's to make, on the command line, and the card tool says of itself that it changes nothing:
    # one that marked a scope to be taken out of the home, with its key, would say something untrue.
    pair = Pair("open")
    pair.receiver.scope_new("stue")
    tool = {one["name"]: one for one in mcp_server.tools()}["aamio_scope_card"]
    assert list(tool["inputSchema"]["properties"]) == ["scope", "name", "valid_for", "via"] and tool["annotations"]["readOnlyHint"] is True
    for given in (True, False, "yes"):
        refused = mcp_server.handle(pair.receiver, request({"name": "aamio_scope_card", "arguments": {"scope": "stue", "once": given}}))["result"]
        assert refused["isError"] is True and refused["structuredContent"]["error_code"] == "invalid_arguments", given
    made = mcp_server.handle(pair.receiver, request({"name": "aamio_scope_card", "arguments": {"scope": "stue"}}))["result"]
    assert made["isError"] is False and "once" not in made["structuredContent"]
    direct = json.loads(mcp_server.dispatch(pair.receiver, "aamio_scope_card", {"scope": "stue", "once": True})["content"][0]["text"])
    assert "once" not in direct and "card" in direct, "nor by a caller that came past the schema"
    assert "once" not in pair.receiver._scope_named("stue") and pair.receiver.poke_list()["doors"] == []


# ------------------------------------------------------------------------------- the review of 12 December 2026

def to_code_of(pair, post_id):
    """The six digits on both sides of a contact: the sender starts."""
    assert pair.sender.poke_pair(post_id)["did"] == "asked" and taken(pair.receiver) == ["asked"]
    assert pair.receiver.poke_pair(post_id)["did"] == "joined" and taken(pair.sender) == ["answered"]
    code = pair.sender.poke_pair(post_id)["contact"]["pair"]["code"]
    assert taken(pair.receiver) == ["code"]
    return code


@pytest.mark.parametrize("status, stored", [(0, False), (0, True), (429, False), (410, False)])
def test_the_partner_is_written_only_when_this_sides_yes_has_reached_them(status, stored):
    # A yes that failed on the network kept its outbox id, and the finish took any id for a yes that had left: the
    # partner was written on this side only, and the yes was never sent again.
    pair, clock, post_id, code = to_the_code()
    a, b = pair.sender, pair.receiver
    a.poke_pair(post_id, code=code, name="kari")
    assert taken(b) == ["heard_yes"]
    real = answer_with(b, status, stored=stored)
    try:
        with pytest.raises(SendFailed) as failed:
            b.poke_pair(post_id, code=code, name="ola")
    finally:
        b.client.post = real
    pair.receiver = b = clock.hold(restarted(pair.service, b))
    taken(b)
    held = kept(b, post_id)
    assert b.partner_list() == [] and held["out"]["id"] == failed.value.message_id
    if status == 410:
        # The other side's address refused it, and will refuse it again: the pairing is over, and nobody is added.
        assert (held["state"], held["why"]) == ("over", "unreachable") and taken(a) == [] and a.partner_list() == []
        assert b.poke_pair(post_id)["note"].startswith("A step from this side could not be delivered: the other side's reply address refused it")
        return
    assert held["state"] == "agreed"
    assert [one for one in b.attention_taken() if one["state"] == "pair_not_finished" and "yours has not reached them yet" in one["what"]]
    assert b.poke_list()["contacts"][0]["pair"]["state"] == "agreed" and taken(a) == (["agreed"] if stored else [])
    again = b.poke_pair(post_id)
    assert again["did"] == "sent_again" and again["contact"]["pair"]["state"] == "done"
    assert taken(a) == (["replay"] if stored else ["agreed"])
    assert [p["name"] for p in b.partner_list()] == ["ola"] and [p["name"] for p in a.partner_list()] == ["kari"]


def test_what_is_said_while_this_sides_yes_has_not_reached_them():
    pair, clock, post_id, code = to_the_code()
    a, b = pair.sender, pair.receiver
    real = answer_with(a, 0, stored=False)
    try:
        with pytest.raises(SendFailed):
            a.poke_pair(post_id, code=code, name="kari")
    finally:
        a.client.post = real
    said = a.poke_list()["contacts"][0]["pair"]
    assert (said["state"], said["you"]) == ("code", "yes")
    b.poke_pair(post_id, code=code, name="ola")
    came = steps(a)
    assert [one["taken"] for one in came] == ["agreed"] and came[0]["note"] == (
        "Both of you have said yes, and yours has not reached them yet: aamio poke pair %s sends it again, and the partner is written when it has." % post_id)
    assert a.partner_list() == []
    wanting = a.poke_pair(post_id)
    assert wanting["did"] == "sent_again" and wanting["contact"]["pair"]["state"] == "done" and [p["name"] for p in a.partner_list()] == ["kari"]


def test_a_door_for_one_invitation_stays_until_this_sides_yes_has_reached_them():
    pair, clock, post_id, card, made = carded(once=True)
    code = to_code_of(pair, post_id)
    a, b = pair.sender, pair.receiver
    a.poke_pair(post_id, code=code, name="kari")
    assert taken(b) == ["heard_yes"]
    real = answer_with(b, 0, stored=False)
    try:
        with pytest.raises(SendFailed):
            b.poke_pair(post_id, code=code, name="ola")
    finally:
        b.client.post = real
    pair.receiver = b = clock.hold(restarted(pair.service, b))
    taken(b)
    assert [one["name"] for one in b.scope_list()] == ["stue"] and b.poke_list()["doors"] == ["stue"] and b.partner_list() == []
    assert b.poke_pair(post_id)["contact"]["pair"]["state"] == "done" and taken(a) == ["agreed"]
    assert b.scope_list() == [] and b.poke_list()["doors"] == [] and [p["name"] for p in b.partner_list()] == ["ola"]


def test_a_door_for_one_invitation_goes_when_the_pairing_is_done_after_its_poke_has_ended():
    pair, clock, post_id, card, made = carded(once=True)
    b = pair.receiver
    # The poke ends before the pairing does: a contact outlives the poke it came from.
    path = os.path.join(b.home, "pokes.json")
    with open(path, encoding="utf-8") as handle:
        state = json.load(handle)
    state["pokes"][post_id]["expire_at"] = int(time.time()) - 1
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(state, handle)
    # A read of the board writes pokes.json again, and an ended poke goes from it unless a contact lives over it.
    assert pair.receiver.pokes.read_once(0)[0] == 200
    with open(path, encoding="utf-8") as handle:
        assert post_id in json.load(handle)["pokes"], "kept while its contact lives"
    through(pair, post_id)
    assert b.scope_list() == [] and b.poke_list()["doors"] == [] and [p["name"] for p in b.partner_list()] == ["ola"]


def test_a_no_after_this_sides_yes_is_refused():
    pair, clock, post_id, code = to_the_code()
    pair.sender.poke_pair(post_id, code=code, name="kari")
    assert refusal(pair.sender.poke_pair, post_id, refuse=True) == "pair_already_confirmed" and kept(pair.sender, post_id)["said"] == "yes"
    assert taken(pair.receiver) == ["heard_yes"], "the yes went, and nothing after it"
    assert pair.receiver.poke_pair(post_id, code=code, name="ola")["contact"]["pair"]["state"] == "done" and taken(pair.sender) == ["agreed"]
    assert [p["name"] for p in pair.sender.partner_list()] == ["kari"] and [p["name"] for p in pair.receiver.partner_list()] == ["ola"]


def test_a_step_of_a_pairing_goes_by_poke_pair_alone():
    # The other side takes a step from this key as this owner's word: one sent by aamio_send let a model over MCP say
    # the owner's yes, or no, and choose the medium bound.
    pair, clock, post_id, code = to_the_code()
    w = pair.sender.contact_list()[0]["w"]
    step = {"v": 1, "id": post_id, "step": "yes", "via": []}
    assert refusal(pair.sender.send, w, "yes", {"aamio_pair": step}) == "reserved_data"
    assert refusal(pair.sender.board_answer, post_id, "yes", {"aamio_pair": step}) == "reserved_data"
    reply = mcp_server.dispatch(pair.sender, "aamio_send", {"to": w, "text": "yes", "data": {"aamio_pair": step}})
    assert reply["isError"] is True and json.loads(reply["content"][0]["text"])["error_code"] == "reserved_data"
    assert taken(pair.receiver) == [] and kept(pair.receiver, post_id)["heard"] is None


def test_over_2026_07_28_the_answer_counts_for_the_name_the_user_was_shown():
    pair, clock, post_id, code = to_the_code()
    call = {"name": "aamio_poke_pair", "arguments": {"id": post_id, "name": "kari"}}
    asked = mcp_server.handle(pair.sender, request(call))["result"]
    other = {"name": "aamio_poke_pair", "arguments": {"id": post_id, "name": "mallory"}}
    answered = dict(other, inputResponses={mcp_server.PAIR_QUESTION: {"action": "accept", "content": {"code": code}}}, requestState=asked["requestState"])
    again = mcp_server.handle(pair.sender, request(answered, rid=2))["result"]
    assert again["resultType"] == "input_required" and "under the name mallory" in again["inputRequests"][mcp_server.PAIR_QUESTION]["params"]["message"]
    assert kept(pair.sender, post_id)["said"] is None and taken(pair.receiver) == []


def test_the_command_without_a_form_takes_the_name_the_address_book_has():
    pair, clock, post_id, code = to_the_code()
    # As an earlier version wrote it: a name of two words, which a shell splits.
    with open(os.path.join(pair.sender.home, "partners.json"), "w", encoding="utf-8") as handle:
        json.dump([{"name": "Ola Nordmann", "key": pair.receiver.keys.public}], handle)
    pair.sender = clock.hold(restarted(pair.service, pair.sender))
    error, said = called(pair.sender, {"id": post_id}, None)
    assert error is True and said["error_code"] == "no_dialog" and said["by_hand"]["command"].endswith("poke pair %s --code DIGITS" % post_id)
    error, said = called(pair.sender, {"id": post_id, "name": "kari"}, None)
    assert said["by_hand"]["command"].endswith("poke pair %s --code DIGITS --name kari" % post_id)


def test_over_mcp_a_partner_with_no_name_yet_is_named_by_the_user_through_the_model():
    pair, clock, post_id, code = to_the_code()
    error, said = called(pair.receiver, {"id": post_id}, Asked())
    assert error is True and said["error_code"] == "pair_name_needed" and "call aamio_poke_pair again with it as name" in said["fix"]
    assert "--code" not in said["error"] + said["fix"] and kept(pair.receiver, post_id)["said"] is None


def test_a_name_that_differs_from_another_partners_only_in_case_is_no_yes():
    pair, clock, post_id, code = to_the_code()
    pair.receiver.partner_add("Ola", Keys.generate().public)
    assert refusal(pair.receiver.poke_pair, post_id, code=code, name="ola") == "pair_name_taken" and kept(pair.receiver, post_id)["said"] is None
    assert taken(pair.sender) == []


def test_a_partner_added_by_hand_under_a_name_another_differs_from_in_case_keeps_its_name():
    pair, clock, post_id, code = to_the_code()
    pair.receiver.poke_pair(post_id, code=code, name="ola")
    pair.sender.poke_pair(post_id, code=code, name="kari")
    pair.receiver.partner_add("naboen", pair.sender.keys.public)
    pair.receiver.partner_add("OLA", Keys.generate().public)
    assert taken(pair.receiver) == ["agreed"] and kept(pair.receiver, post_id)["state"] == "done"
    assert sorted(p["name"] for p in pair.receiver.partner_list()) == ["OLA", "naboen"]


def test_the_finish_takes_the_name_the_yes_was_said_with(monkeypatch):
    # Said in a runtime that knows more letters, a name is not refused by another runtime's older reading of the rule
    # when the partner is written: the other side has written its partner by then.
    pair, clock, post_id, code = to_the_code()
    pair.receiver.poke_pair(post_id, code=code, name="ola")
    pair.sender.poke_pair(post_id, code=code, name="kari")
    # This runtime's reading of the rule from here on takes no name at all.
    monkeypatch.setattr("aamio.runtime.PARTNER_NAME_NEW", re.compile("(?!)"))
    assert taken(pair.receiver) == ["agreed"] and [p["name"] for p in pair.receiver.partner_list()] == ["ola"]


def test_the_owners_word_on_a_door_for_one_invitation_keeps_it():
    pair = Pair("open")
    receiver = pair.receiver
    receiver.scope_new("stue")
    receiver.scope_new("hall")
    first = receiver.scope_card("stue", valid_for=600, once=True)
    later = receiver.scope_card("stue", valid_for=86400)
    assert later["once"] is True and later["door_until"] == later["expires_at"] + 3600 and receiver._scope_named("stue")["once"] == later["expires_at"] > first["expires_at"]
    assert later["note"].endswith("when a pairing has been done through it, or an hour after the card has ended.")
    receiver.scope_card("hall", once=True)
    receiver.poke_door("hall")
    assert "once" not in receiver._scope_named("hall") and "hall" in receiver.poke_list()["doors"]
    receiver.poke_door("stue", on=False)
    assert "once" not in receiver._scope_named("stue") and receiver.poke_list()["doors"] == ["hall"]


def test_a_card_for_one_invitation_that_cannot_be_marked_leaves_a_door_and_no_mark():
    pair = Pair("open")
    receiver = pair.receiver
    receiver.scope_new("stue")
    blocked = os.path.join(receiver.home, "scopes.json.tmp")
    os.mkdir(blocked)
    with pytest.raises(Exception) as failed:
        receiver.scope_card("stue", once=True)
    os.rmdir(blocked)
    assert "aamio poke door stue --off takes that back" in str(failed.value)
    assert "once" not in receiver._scope_named("stue") and receiver.poke_list()["doors"] == ["stue"]


def test_a_door_taken_out_meanwhile_is_not_said_to_be_left(monkeypatch):
    pair = Pair("open")
    receiver = pair.receiver
    receiver.scope_new("stue")
    now = [1797000000]
    monkeypatch.setattr("aamio.runtime.time.time", lambda: now[0])
    receiver.scope_card("stue", valid_for=60, once=True)
    now[0] += 3700
    real = receiver.pokes.set_door

    def another_tidy_first(name, on):
        # Another tidy took the door out between this one's look and its work.
        receiver.scope_remove(name)
        return real(name, on) if receiver._scope(name) is not None else None
    monkeypatch.setattr(receiver.pokes, "set_door", another_tidy_first)
    receiver._doors_once_tidy()
    assert [one for one in receiver.attention_taken() if one["state"] == "door_left"] == [] and receiver.scope_list() == []


def test_a_read_hands_over_no_more_than_its_budget_with_steps_of_a_pairing_in_it():
    pair, clock, post_id = in_contact()
    junk = {"from": pair.sender.keys.hash[:8], "text": "x", "data": {"aamio_pair": 0}}
    direct(pair.sender, pair.receiver, junk, channel="board")
    (first,) = pair.receiver.read()
    unread = dict(first, body=dict(first["body"], data={"aamio_pair": 0}))
    weighed_before = len(json.dumps(unread, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    for _ in range(3):
        direct(pair.sender, pair.receiver, junk, channel="board")
    budget = 2 * weighed_before + 10
    handed = pair.receiver.read(max_bytes=budget)
    sizes = [len(json.dumps(one, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) for one in handed]
    assert handed and (len(handed) == 1 or sum(sizes) <= budget), (budget, sizes)


def test_a_step_handed_over_as_it_came_is_weighed_as_it_came():
    # Not verified, a message's data.aamio_pair is handed over as it came, with no view put in its place: weighed at the
    # view alone, a large one went through the budget.
    from signing import stored
    from test_muted_and_generations import Service, build
    runtime = build(Service(), [], None, listener=False)
    w = runtime.channels["inbox"].w
    rows = [stored(w, 1, json.dumps({"text": "first"}), keys=None, type="json"),
            stored(w, 2, json.dumps({"text": "second", "data": {"aamio_pair": "x" * 4000}}), keys=None, type="json")]
    runtime.client.read = lambda w_, read_key, after, wait, **limits: (200, {"exists": True, "created_at": 1000, "messages": [one for one in rows if one["seq"] > after], "next": 2})
    state, entries = runtime.poll(runtime.channels["inbox"], 0, max_bytes=2000)
    assert [one["seq"] for one in entries] == [1] and entries[0]["verified"] is False
    state, entries = runtime.poll(runtime.channels["inbox"], 0, max_bytes=2000)
    assert [one["seq"] for one in entries] == [2] and entries[0]["body"]["data"]["aamio_pair"] == "x" * 4000, "alone it is handed over, as it came"


def test_the_one_who_was_knocked_on_pairs_once_its_answer_has_been_delivered():
    pair = Pair("open")
    Clock(pair.sender, pair.receiver)
    post_id, sent = pair.invited()
    real = answer_with(pair.receiver, 0, stored=False)
    try:
        try:
            pair.receiver.poke_answer(post_id, "Hei.")
        except SendFailed:
            pass
    finally:
        pair.receiver.client.post = real
    refused = refusal(pair.receiver.poke_pair, post_id)
    assert refused == "pair_not_open" and taken(pair.sender) == []
    (entry,) = [one for one in pair.receiver.outbox.values() if one.get("action_kind") == "contact_reply"]
    assert [row["status"] for row in pair.receiver.outbox_retry(entry["id"])] == ["delivered"]
    read_all(pair.sender)
    assert pair.receiver.poke_pair(post_id)["did"] == "asked" and taken(pair.sender) == ["asked"]


def test_a_step_sent_before_its_id_was_written_back_is_found_and_not_sent_twice():
    # The process ended after the send and before the outbox id was written into the pairing: the next call made a
    # second envelope for the same step.
    pair, clock, post_id = in_contact()
    real = pair.sender._send

    def sent_then_stopped(*args, **kwargs):
        real(*args, **kwargs)
        raise KeyboardInterrupt()

    pair.sender._send = sent_then_stopped
    with pytest.raises(KeyboardInterrupt):
        pair.sender.poke_pair(post_id)
    pair.sender._send = real
    assert kept(pair.sender, post_id)["out"]["id"] is None and taken(pair.receiver) == ["asked"]
    sends = len([one for one in pair.sender.outbox.values() if one.get("pair_id") == post_id])
    again = pair.sender.poke_pair(post_id)
    assert again["did"] == "nothing" and len([one for one in pair.sender.outbox.values() if one.get("pair_id") == post_id]) == sends == 1
    assert kept(pair.sender, post_id)["out"]["id"] is not None and taken(pair.receiver) == []


def test_a_number_that_has_not_left_goes_before_the_yes():
    pair, clock, post_id = in_contact()
    a, b = pair.sender, pair.receiver
    assert a.poke_pair(post_id)["did"] == "asked" and taken(b) == ["asked"]
    assert b.poke_pair(post_id)["did"] == "joined" and taken(a) == ["answered"]

    def stopped(*args, **kwargs):
        raise KeyboardInterrupt()

    real = a._send
    a._send = stopped
    with pytest.raises(KeyboardInterrupt):
        a.poke_pair(post_id)
    a._send = real
    code = kept(a, post_id)["code"]
    assert taken(b) == []
    said = a.poke_pair(post_id, code=code, name="kari")
    assert said["did"] == "said_yes" and taken(b) == ["code", "heard_yes"]


def test_forgetting_a_yes_that_was_delivered_does_not_keep_the_partner_back():
    # The outbox entry is how the pairing knows its yes reached them: forgotten, it says so in the pairing first.
    pair, clock, post_id, code = to_the_code()
    real = answer_with(pair.sender, 0, stored=True)
    try:
        with pytest.raises(SendFailed) as failed:
            pair.sender.poke_pair(post_id, code=code, name="kari")
    finally:
        pair.sender.client.post = real
    assert [row["status"] for row in pair.sender.outbox_retry(failed.value.message_id)] == ["delivered"]
    assert "delivered" not in kept(pair.sender, post_id)["out"]
    blocked = os.path.join(pair.sender.home, "contacts.json.tmp")
    os.mkdir(blocked)
    assert refusal(pair.sender.outbox_forget, failed.value.message_id) == "not_saved" and failed.value.message_id in pair.sender.outbox
    assert "delivered" not in kept(pair.sender, post_id)["out"], "as it was, in memory too"
    os.rmdir(blocked)
    assert pair.sender.outbox_forget(failed.value.message_id)["forgotten"] is True and kept(pair.sender, post_id)["out"]["delivered"] is True
    assert taken(pair.receiver) == ["heard_yes", "replay"]
    pair.receiver.poke_pair(post_id, code=code, name="ola")
    assert taken(pair.sender) == ["agreed"] and [p["name"] for p in pair.sender.partner_list()] == ["kari"]


def yes_of(runtime):
    """The ids of the outbox entries that carry this side's yes."""
    return [one["id"] for one in runtime.outbox.values() if one.get("pair_step") == "yes"]


@pytest.mark.parametrize("stored", [False, True])
def test_a_step_whose_outcome_is_open_is_not_forgotten_while_its_pairing_needs_it(stored):
    # Forgotten, the next poke pair sent the same step again as a new message, which the other side had perhaps taken
    # already, and nothing could tell (a review of 12 December 2026).
    pair, clock, post_id, code = to_the_code()
    a, b = pair.sender, pair.receiver
    a.poke_pair(post_id, code=code, name="kari")
    assert taken(b) == ["heard_yes"]
    real = answer_with(b, 0, stored=stored)
    try:
        with pytest.raises(SendFailed) as failed:
            b.poke_pair(post_id, code=code, name="ola")
    finally:
        b.client.post = real
    pair.receiver = b = clock.hold(restarted(pair.service, b))
    sent = failed.value.message_id
    assert refusal(b.outbox_forget, sent) == "pair_step_open" and sent in b.outbox and kept(b, post_id)["out"] == {"step": "yes", "id": sent}
    pair.receiver = b = clock.hold(restarted(pair.service, b))
    again = b.poke_pair(post_id)
    assert again["did"] == "sent_again" and again["contact"]["pair"]["state"] == "done" and yes_of(b) == [sent]
    assert taken(a) == (["agreed", "replay"] if stored else ["agreed"])
    assert [p["name"] for p in a.partner_list()] == ["kari"] and [p["name"] for p in b.partner_list()] == ["ola"]


def test_forgetting_a_step_delivered_before_its_id_was_written_back_keeps_that_it_reached_them():
    pair, clock, post_id, code = to_the_code()
    a, b = pair.sender, pair.receiver
    a.poke_pair(post_id, code=code, name="kari")
    assert taken(b) == ["heard_yes"]
    real = b._send

    def sent_then_stopped(*args, **kwargs):
        real(*args, **kwargs)
        raise KeyboardInterrupt()

    b._send = sent_then_stopped
    with pytest.raises(KeyboardInterrupt):
        b.poke_pair(post_id, code=code, name="ola")
    b._send = real
    pair.receiver = b = clock.hold(restarted(pair.service, b))
    (sent,) = yes_of(b)
    assert kept(b, post_id)["out"] == {"step": "yes", "id": None}
    said = b.outbox_forget(sent)
    assert said["forgotten"] is True and "pair_note" not in said and kept(b, post_id)["out"] == {"step": "yes", "id": sent, "delivered": True}
    pair.receiver = b = clock.hold(restarted(pair.service, b))
    assert b.poke_pair(post_id)["contact"]["pair"]["state"] == "done" and yes_of(b) == []
    assert taken(a) == ["agreed"] and [p["name"] for p in a.partner_list()] == ["kari"] and [p["name"] for p in b.partner_list()] == ["ola"]


def test_a_door_for_one_invitation_goes_when_a_forgotten_yes_had_reached_them():
    pair, clock, post_id, card, made = carded(once=True)
    code = to_code_of(pair, post_id)
    a, b = pair.sender, pair.receiver
    a.poke_pair(post_id, code=code, name="kari")
    assert taken(b) == ["heard_yes"]
    real = b._send

    def sent_then_stopped(*args, **kwargs):
        real(*args, **kwargs)
        raise KeyboardInterrupt()

    b._send = sent_then_stopped
    with pytest.raises(KeyboardInterrupt):
        b.poke_pair(post_id, code=code, name="ola")
    pair.receiver = b = clock.hold(restarted(pair.service, b))
    (sent,) = yes_of(b)
    assert kept(b, post_id)["out"] == {"step": "yes", "id": None} and b.outbox_forget(sent)["forgotten"] is True
    pair.receiver = b = clock.hold(restarted(pair.service, b))
    assert b.poke_pair(post_id)["contact"]["pair"]["state"] == "done" and yes_of(b) == [] and taken(a) == ["agreed"]
    assert b.scope_list() == [] and b.poke_list()["doors"] == [] and [p["name"] for p in b.partner_list()] == ["ola"]


def test_forgetting_a_step_its_inbox_refused_for_good_ends_the_pairing_and_sends_nothing_new():
    pair, clock, post_id, code = to_the_code()
    a, b = pair.sender, pair.receiver
    a.poke_pair(post_id, code=code, name="kari")
    assert taken(b) == ["heard_yes"]
    real = answer_with(b, 410, stored=False)
    try:
        with pytest.raises(SendFailed) as failed:
            b.poke_pair(post_id, code=code, name="ola")
    finally:
        b.client.post = real
    pair.receiver = b = clock.hold(restarted(pair.service, b))
    sent = failed.value.message_id
    blocked = os.path.join(b.home, "contacts.json.tmp")
    os.mkdir(blocked)
    assert refusal(b.outbox_forget, sent) == "not_saved" and sent in b.outbox and kept(b, post_id)["out"] == {"step": "yes", "id": sent}
    assert b._contact_record(post_id)["pair"]["out"] == {"step": "yes", "id": sent}, "as it was, in memory too"
    os.rmdir(blocked)
    said = b.outbox_forget(sent)
    assert said["forgotten"] is True and "pair_note" not in said and kept(b, post_id)["out"] == {"step": "yes", "id": sent, "refused": 410}
    pair.receiver = b = clock.hold(restarted(pair.service, b))
    posts = []
    post = b.client.post
    b.client.post = lambda *given, **more: posts.append(given[0]) or post(*given, **more)
    shown = b.poke_pair(post_id)["contact"]["pair"]
    assert (shown["state"], shown["why"]) == ("over", "unreachable") and posts == []
    assert [one for one in b.attention_taken() if one["state"] == "pair_over" and ("The send was %s, answered 410." % sent) in one["what"]]
    assert taken(a) == [] and a.partner_list() == [] and b.partner_list() == []


@pytest.mark.parametrize("how", ["try_later", "never_left"])
def test_forgetting_a_step_of_which_nothing_was_stored_says_the_next_poke_pair_sends_it_again(how):
    pair, clock, post_id, code = to_the_code()
    a, b = pair.sender, pair.receiver
    a.poke_pair(post_id, code=code, name="kari")
    assert taken(b) == ["heard_yes"]
    if how == "try_later":
        real = answer_with(b, 429, stored=False)
        try:
            with pytest.raises(SendFailed):
                b.poke_pair(post_id, code=code, name="ola")
        finally:
            b.client.post = real
        pair.receiver = b = clock.hold(restarted(pair.service, b))
    else:
        def stopped(*given, **more):
            raise KeyboardInterrupt()

        real, b._deliver = b._deliver, stopped
        with pytest.raises(KeyboardInterrupt):
            b.poke_pair(post_id, code=code, name="ola")
        b._deliver = real
    (sent,) = yes_of(b)
    said = b.outbox_forget(sent)
    assert said["outcome"] == ("refused" if how == "try_later" else "never_sent") and said["pair_note"] == (
        "This was the last step from this side in the pairing with the contact %s, and nothing of it was stored: aamio poke pair %s sends "
        "the step again as a new message, and the pairing goes on once it has reached them." % (post_id, post_id))
    assert kept(b, post_id)["out"] == {"step": "yes", "id": None} and yes_of(b) == []
    again = b.poke_pair(post_id)
    assert again["did"] == "sent_again" and again["contact"]["pair"]["state"] == "done"
    assert taken(a) == ["agreed"] and [p["name"] for p in a.partner_list()] == ["kari"] and [p["name"] for p in b.partner_list()] == ["ola"]


def test_the_send_a_step_was_given_last_is_the_one_looked_at_when_an_earlier_one_never_left():
    # The first send of the yes never left, and the second one's answer was lost: the step's state is the second one's.
    # Looked for by what it is, the first was found, and every poke pair sent the yes again as a new message.
    pair, clock, post_id, code = to_the_code()
    a, b = pair.sender, pair.receiver
    a.poke_pair(post_id, code=code, name="kari")
    assert taken(b) == ["heard_yes"]

    def stopped(*given, **more):
        raise KeyboardInterrupt()

    real, b._deliver = b._deliver, stopped
    with pytest.raises(KeyboardInterrupt):
        b.poke_pair(post_id, code=code, name="ola")
    b._deliver = real
    (never,) = yes_of(b)
    post = answer_with(b, 0, stored=True)
    try:
        with pytest.raises(SendFailed) as failed:
            b.poke_pair(post_id)
    finally:
        b.client.post = post
    assert yes_of(b) == [never, failed.value.message_id] and kept(b, post_id)["out"] == {"step": "yes", "id": failed.value.message_id}
    again = b.poke_pair(post_id)
    assert again["did"] == "sent_again" and again["contact"]["pair"]["state"] == "done" and yes_of(b) == [never, failed.value.message_id]
    assert taken(a) == ["agreed", "replay"] and [p["name"] for p in a.partner_list()] == ["kari"] and [p["name"] for p in b.partner_list()] == ["ola"]


def test_a_yes_that_reached_them_after_one_that_never_left_is_found_when_its_id_was_not_written_back():
    # Two stops around the yes: the first send never left, and the second reached them and the process ended before its
    # id was written into the pairing. The pairing still named the first, and the next poke pair sent the yes a third time
    # as a new message, which the other side took as the same yes again (a review of 12 December 2026).
    pair, clock, post_id, code = to_the_code()
    a, b = pair.sender, pair.receiver
    a.poke_pair(post_id, code=code, name="kari")
    assert taken(b) == ["heard_yes"]

    def stopped(*given, **more):
        raise KeyboardInterrupt()

    real, b._deliver = b._deliver, stopped
    with pytest.raises(KeyboardInterrupt):
        b.poke_pair(post_id, code=code, name="ola")
    b._deliver = real
    (never,) = yes_of(b)
    send = b._send

    def sent_then_stopped(*given, **more):
        send(*given, **more)
        raise KeyboardInterrupt()

    b._send = sent_then_stopped
    with pytest.raises(KeyboardInterrupt):
        b.poke_pair(post_id)
    b._send = send
    went = yes_of(b)
    assert len(went) == 2 and went[0] == never and kept(b, post_id)["out"]["id"] == never and outbox_outcome(b.outbox[went[1]]) == "delivered"
    pair.receiver = b = clock.hold(restarted(pair.service, b))
    again = b.poke_pair(post_id)
    assert yes_of(b) == went and kept(b, post_id)["out"]["id"] == went[1] and again["contact"]["pair"]["state"] == "done"
    assert taken(a) == ["agreed"] and [p["name"] for p in a.partner_list()] == ["kari"] and [p["name"] for p in b.partner_list()] == ["ola"]


@pytest.mark.parametrize("apart", [0, 1])
def test_a_yes_whose_second_try_was_stored_with_its_answer_lost_goes_on_as_that_try(apart):
    # The first try of the yes never left, and the second was stored at the service with its answer lost, and the process
    # stopped before its id was written into the pairing. Opened again, the first was read as open beside the second,
    # and in the same second the pairing went on with the first: the yes went a third time as a new message, and the
    # second could be forgotten (a review of 13 December 2026).
    pair, clock, post_id, code = to_the_code()
    a, b = pair.sender, pair.receiver
    a.poke_pair(post_id, code=code, name="kari")
    assert taken(b) == ["heard_yes"]
    now = int(time.time())

    def stopped(*given, **more):
        raise KeyboardInterrupt()

    with mock.patch.object(time, "time", lambda: float(now)):
        real, b._deliver = b._deliver, stopped
        try:
            with pytest.raises(KeyboardInterrupt):
                b.poke_pair(post_id, code=code, name="ola")
        finally:
            b._deliver = real
    (never,) = yes_of(b)
    send = b._send

    def stored_then_stopped(*given, **more):
        try:
            return send(*given, **more)
        except SendFailed:
            raise KeyboardInterrupt() from None

    post = answer_with(b, 0, stored=True)
    b._send = stored_then_stopped
    try:
        with mock.patch.object(time, "time", lambda: float(now + apart)):
            with pytest.raises(KeyboardInterrupt):
                b.poke_pair(post_id)
    finally:
        b._send = send
        b.client.post = post
    first, second = yes_of(b)
    assert first == never and kept(b, post_id)["out"]["id"] == never
    pair.receiver = b = clock.hold(restarted(pair.service, b))
    with pytest.raises(CodedValueError) as held:
        b.outbox_forget(second)
    assert held.value.error_code == "pair_step_open", "the second try is the one the pairing needs"
    again = b.poke_pair(post_id)
    assert yes_of(b) == [first, second] and kept(b, post_id)["out"]["id"] == second and again["contact"]["pair"]["state"] == "done"
    assert taken(a) == ["agreed", "replay"] and [p["name"] for p in a.partner_list()] == ["kari"] and [p["name"] for p in b.partner_list()] == ["ola"]


@pytest.mark.parametrize("damaged", [b"{not json", b'{"version": 1, "contacts": {}}', b'{"version": 1, "contacts": [null]}', b'{"version": 1, "contacts": [{}]}', b""],
                         ids=["not_json", "no_list", "no_record", "no_contact", "empty"])
def test_a_step_is_not_forgotten_while_contacts_json_cannot_be_read(damaged):
    # The yes was stored at the service with its answer lost. With contacts.json unreadable for the process that forgot
    # it, the step looked like no pairing's and went, and the next poke pair sent the yes again as a new message (a
    # review of 13 December 2026). A file that holds no list of contacts, lists a row that is no contact as one is written,
    # or is empty, which this home never writes, says nothing sure of them either; and the file is not cleaned while it
    # does, so the next process refuses as well (the second review that day).
    pair, clock, post_id, code = to_the_code()
    a, b = pair.sender, pair.receiver
    a.poke_pair(post_id, code=code, name="kari")
    assert taken(b) == ["heard_yes"]
    post = answer_with(b, 0, stored=True)
    try:
        with pytest.raises(SendFailed) as failed:
            b.poke_pair(post_id, code=code, name="ola")
    finally:
        b.client.post = post
    message_id = failed.value.message_id
    path = os.path.join(b.home, "contacts.json")
    with open(path, "rb") as handle:
        whole = handle.read()
    b.close()
    with open(path, "wb") as handle:
        handle.write(damaged)
    for attempt in range(2):
        pair.receiver = b = clock.hold(restarted(pair.service, b))
        for again in range(2):
            with pytest.raises(CodedRuntimeError) as unread:
                b.outbox_forget(message_id)
            assert unread.value.error_code == "state_unreadable" and message_id in b.outbox, "refused, again from what this process holds, and in the next process"
        # A different poke between attempts must not replace the damaged file with an unrelated contact.
        if attempt == 0:
            sent = b.poke_send(to=a.keys.hash[:8], text="Separate invitation")
            assert sent["contact"] is None and "contacts.json" in sent["contact_note"]
            with pytest.raises(CodedRuntimeError) as blocked:
                b.poke_pair(post_id)
            assert blocked.value.error_code == "state_unreadable" and yes_of(b) == [message_id]
        b.close()
        with open(path, "rb") as handle:
            assert handle.read() == damaged, "the file is as it was: nothing cleaned it while it said nothing sure"
    with open(path, "wb") as handle:
        handle.write(whole)
    pair.receiver = b = clock.hold(restarted(pair.service, b))
    again = b.poke_pair(post_id)
    assert again["contact"]["pair"]["state"] == "done" and yes_of(b) == [message_id]
    assert taken(a) == ["agreed", "replay"] and [p["name"] for p in a.partner_list()] == ["kari"] and [p["name"] for p in b.partner_list()] == ["ola"]


def test_a_step_is_not_forgotten_when_one_read_of_contacts_json_fails(monkeypatch):
    # What contacts.json lists and whether it can be trusted come from one read: a read that failed alone, after one that
    # did not, was taken for no contacts, and let the open step be forgotten (a review of 13 December 2026).
    pair, clock, post_id, code = to_the_code()
    a, b = pair.sender, pair.receiver
    a.poke_pair(post_id, code=code, name="kari")
    assert taken(b) == ["heard_yes"]
    post = answer_with(b, 0, stored=True)
    try:
        with pytest.raises(SendFailed) as failed:
            b.poke_pair(post_id, code=code, name="ola")
    finally:
        b.client.post = post
    message_id = failed.value.message_id
    b.close()
    real_open, reads = builtins.open, []

    def flaky(path, mode="r", *args, **kwargs):
        if os.path.basename(str(path)) == "contacts.json" and "r" in mode and not set("wax+") & set(mode):
            reads.append(path)
            if len(reads) == 2:
                raise OSError(errno.EIO, "the disk did not answer (test)")
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", flaky)
    try:
        pair.receiver = b = clock.hold(restarted(pair.service, b))
        with pytest.raises((CodedValueError, CodedRuntimeError)) as kept:
            b.outbox_forget(message_id)
    finally:
        monkeypatch.setattr(builtins, "open", real_open)
    assert kept.value.error_code in ("pair_step_open", "state_unreadable") and message_id in b.outbox, (kept.value.error_code, reads)
    again = b.poke_pair(post_id)
    assert again["contact"]["pair"]["state"] == "done" and yes_of(b) == [message_id]
    assert taken(a) == ["agreed", "replay"] and [p["name"] for p in a.partner_list()] == ["kari"] and [p["name"] for p in b.partner_list()] == ["ola"]


def test_a_step_before_the_yes_that_their_inbox_refuses_for_good_ends_the_pairing_at_the_next_poke_pair():
    # Only a yes is finished by a read: a number their inbox will not take is found by the next poke pair, which ends
    # the pairing and sends nothing.
    pair, clock, post_id = in_contact()
    a, b = pair.sender, pair.receiver
    assert a.poke_pair(post_id)["did"] == "asked" and taken(b) == ["asked"]
    real = answer_with(b, 410, stored=False)
    try:
        with pytest.raises(SendFailed):
            b.poke_pair(post_id)
    finally:
        b.client.post = real
    posts = []
    b.client.post = lambda *given, **more: posts.append(given[0]) or real(*given, **more)
    shown = b.poke_pair(post_id)["contact"]["pair"]
    assert (shown["state"], shown["why"]) == ("over", "unreachable") and posts == [] and taken(a) == []


def test_a_step_that_reached_them_is_known_to_have_when_the_outbox_is_moved_away():
    # What a runtime says to do with an outbox it cannot read: move it away, and start without what was in it. A step
    # that had reached them is known by the pairing as such, and is not sent again.
    pair, clock, post_id = in_contact()
    a, b = pair.sender, pair.receiver
    assert a.poke_pair(post_id)["did"] == "asked" and taken(b) == ["asked"]
    assert kept(a, post_id)["out"]["delivered"] is True
    a.close()
    os.replace(os.path.join(a.home, "outbox.json"), os.path.join(a.home, "outbox.json.moved"))
    pair.sender = a = clock.hold(restarted(pair.service, a))
    assert a.outbox == {} and a.poke_pair(post_id)["did"] == "nothing" and taken(b) == []


def test_an_entry_of_the_same_step_to_another_key_is_not_taken_for_the_one_this_side_sent():
    pair, clock, post_id = in_contact()
    real = pair.sender._send

    def sent_then_stopped(*args, **kwargs):
        real(*args, **kwargs)
        raise KeyboardInterrupt()

    pair.sender._send = sent_then_stopped
    with pytest.raises(KeyboardInterrupt):
        pair.sender.poke_pair(post_id)
    pair.sender._send = real
    (entry,) = [one for one in pair.sender.outbox.values() if one.get("pair_id") == post_id]
    entry["to_key"] = Keys.generate().public
    pair.sender.poke_pair(post_id)
    assert len([one for one in pair.sender.outbox.values() if one.get("pair_id") == post_id]) == 2
    assert kept(pair.sender, post_id)["out"]["id"] not in (None, entry["id"])


def test_forgetting_an_earlier_step_leaves_the_pairing_as_it_is():
    pair, clock, post_id, code = to_the_code()
    a = pair.sender
    before = kept(a, post_id)
    (commit,) = [one["id"] for one in a.outbox.values() if one.get("pair_id") == post_id and one.get("pair_step") == "commit"]
    assert before["out"]["step"] == "reveal" and a.outbox_forget(commit)["forgotten"] is True and kept(a, post_id) == before


def test_a_step_of_a_pairing_that_is_over_is_forgotten_as_any_message():
    pair, clock, post_id, code = to_the_code()
    a, b = pair.sender, pair.receiver
    real = answer_with(a, 0, stored=False)
    try:
        with pytest.raises(SendFailed) as failed:
            a.poke_pair(post_id, code=code, name="kari")
    finally:
        a.client.post = real
    b.poke_pair(post_id, refuse=True)
    assert taken(a) == ["refused"] and kept(a, post_id)["state"] == "over"
    said = a.outbox_forget(failed.value.message_id)
    assert said["forgotten"] is True and said["outcome"] == "unknown" and "pair_note" not in said


# ---------------------------------------------------------------------------------------------- the command line

def test_the_command_line_takes_the_step_the_digits_the_name_and_the_no(monkeypatch, capsys):
    seen = []

    class Fake:
        def poke_pair(self, post_id, code=None, name=None, refuse=False):
            seen.append((post_id, code, name, refuse))
            return {"did": "nothing"}

        def scope_card(self, name, card_name, valid_for, via, once=False):
            seen.append((name, card_name, valid_for, via, once))
            return {"scope": name}

        def release(self):
            pass

    monkeypatch.setattr(cli, "Runtime", lambda **given: Fake())
    for words in (["poke", "pair", "abc"], ["poke", "pair", "abc", "--code", "123456", "--name", "kari"], ["poke", "pair", "abc", "--no"],
                  ["scope", "card", "stue"], ["scope", "card", "stue", "--once", "--via", "lan"]):
        monkeypatch.setattr(sys, "argv", ["aamio", "--home", "x"] + words)
        assert cli.main() in (0, None)
    capsys.readouterr()
    assert seen == [("abc", None, None, False), ("abc", "123456", "kari", False), ("abc", None, None, True), ("stue", None, None, None, False), ("stue", None, None, "lan", True)]

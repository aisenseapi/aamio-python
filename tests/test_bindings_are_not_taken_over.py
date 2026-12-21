"""An address already bound to a key is not rebound by a claim from another key.

Finding N1 of the health check of 21 September 2026, demonstrated with real
encryption on the 24th: a verified message naming an address in channel or
reply_to bound the signer's key to that address whoever had it before, so a
stranger's signed message naming a partner's address made the next send there
seal to the stranger. The signature proves who made the claim, not who holds
the address. And N2: a poll whose partner was removed while the read was out
still applied the bindings it brought back.
"""

import json
import sys
import time

import pytest

sys.path.insert(0, "src")
sys.path.insert(0, "tests")

import test_poke_contact as pokes
from signing import keypair, stored
from test_muted_and_generations import Service, build

PARTNER = keypair(3)
STRANGER = keypair(8)
ADDRESS = "c" * 20
OTHER = "d" * 20


def claim(runtime, seq, field, address, keys):
    """One signed message on the inbox naming an address in the given field; keys=None is unsigned."""
    return stored(runtime.channels["inbox"].w, seq, json.dumps({field: address, "text": "mine"}), keys=keys, type="json")


def poll_with(runtime, *messages):
    runtime.client.read = lambda w, read_key, after, wait, **limits: (200, {"exists": True, "created_at": 1000, "messages": list(messages), "next": messages[-1]["seq"] if messages else after})
    runtime.attention_taken()
    return runtime.poll(runtime.channels["inbox"], 0)


def test_a_first_claim_is_learned_and_the_same_key_again_changes_nothing():
    runtime = build(Service(), [], None, listener=False)

    state, entries = poll_with(runtime, claim(runtime, 1, "channel", ADDRESS, PARTNER), claim(runtime, 2, "reply_to", OTHER, PARTNER))

    assert state == "ok" and len(entries) == 2
    assert runtime.peers == {ADDRESS: PARTNER.public, OTHER: PARTNER.public}

    state, entries = poll_with(runtime, claim(runtime, 3, "channel", ADDRESS, PARTNER))

    assert runtime.peers[ADDRESS] == PARTNER.public
    assert "binding_conflicts" not in entries[0] and runtime.attention_taken() == []


def test_a_stranger_cannot_rebind_an_address_on_either_field():
    for field in ("channel", "reply_to"):
        runtime = build(Service(), [{"name": "partner", "key": PARTNER.public}], None, listener=False)
        runtime.peers[ADDRESS] = PARTNER.public

        state, entries = poll_with(runtime, claim(runtime, 1, field, ADDRESS, STRANGER))

        assert state == "ok" and len(entries) == 1 and entries[0]["verified"] is True, "the message itself still arrives"
        assert runtime.peers[ADDRESS] == PARTNER.public, field
        assert entries[0]["binding_conflicts"] == [{"field": field, "address": ADDRESS, "claimed_by": STRANGER.public, "bound_to": PARTNER.public}]
        notes = [note for note in runtime.attention_taken() if note["state"] == "binding_conflict"]
        assert len(notes) == 1 and notes[0]["seqs"] == [1], field
        assert "partner" in notes[0]["what"] and ADDRESS in notes[0]["what"] and "kept" in notes[0]["what"]


def test_the_next_send_to_the_address_still_uses_the_kept_key():
    runtime = build(Service(), [], None, listener=False)
    runtime.peers[ADDRESS] = PARTNER.public
    poll_with(runtime, claim(runtime, 1, "channel", ADDRESS, STRANGER))
    sealed_to = []
    runtime._send = lambda w, key, partner, text=None, data=None, reply_to=None, answers=None: sealed_to.append((w, key))

    runtime.send(ADDRESS, "still for the partner")

    assert sealed_to == [(ADDRESS, PARTNER.public)]


def test_a_known_partner_cannot_rebind_another_keys_address_either():
    # A known contact's claim is no proof either: the binding stays until the
    # holder hands the address over afresh, and the conflict is said.
    runtime = build(Service(), [{"name": "partner", "key": PARTNER.public}, {"name": "other", "key": STRANGER.public}], None, listener=False)
    runtime.peers[ADDRESS] = STRANGER.public

    poll_with(runtime, claim(runtime, 1, "channel", ADDRESS, PARTNER))

    assert runtime.peers[ADDRESS] == STRANGER.public
    assert [note["state"] for note in runtime.attention_taken()] == ["binding_conflict"]


def test_an_unverified_claim_and_a_malformed_address_bind_nothing():
    runtime = build(Service(), [], None, listener=False)

    poll_with(runtime, claim(runtime, 1, "channel", ADDRESS, None), claim(runtime, 2, "channel", "not-an-address", PARTNER), claim(runtime, 3, "reply_to", "c" * 21, PARTNER))

    assert runtime.peers == {}


def test_a_poll_whose_partner_was_removed_while_the_read_was_out_applies_nothing_it_brought_back():
    runtime = build(Service(), [{"name": "partner", "key": PARTNER.public}], [PARTNER.public], listener=False)
    inbox = runtime.channels["inbox"]
    # Written to the inbox as it is before the removal, which opens another.
    brought = claim(runtime, 1, "channel", ADDRESS, PARTNER)

    def read(w, read_key, after, wait, **limits):
        # The partner is removed while this read is out, so the key has left
        # the address book by the time the answer arrives.
        runtime.partner_remove("partner")
        return 200, {"exists": True, "created_at": 1000, "messages": [brought], "next": 1}

    runtime.client.read = read

    state, entries = runtime.poll(inbox, 0)

    assert state == "ok" and entries == []
    assert runtime.peers == {}, "the binding the answer carried was not made"
    assert [note["seqs"] for note in runtime.attention.values() if note["state"] == "removed_key"] == [[1]], "and the message passed by is said"


# The same on the board. A post is signed, and that says who wrote it and nothing
# about the address it names: the board checks a key against an inbox only where the
# inbox has a list of keys. Until 0.7.23 the last post read won, so a stranger's post
# naming a partner's inbox made the next send there seal to the stranger, delivered
# and unreadable (21 December 2026).


def board_post(address, public, post_id="p" * 16, seq=1):
    now = int(time.time())
    return {"id": post_id, "seq": seq, "kind": "need", "title": "Looking for a translator", "text": "", "w": address, "key": public, "created_at": now, "expire_at": now + 1800}


def board_of(runtime, *posts):
    """What the board answers this home: these posts to a find and a watch, and each by its id."""
    runtime.client.board_find = lambda body, wait=0: (200, {"posts": [dict(post) for post in posts], "next": 7})
    runtime.client.board_watch = lambda body, wait=0: (200, {"places": [{"posts": [dict(post) for post in posts]} for _ in body["places"]], "next": 7})
    runtime.client.board_get = lambda post_id: next(((200, dict(post)) for post in posts if post["id"] == post_id), (404, {}))


def read_board(runtime, read):
    return (runtime.board_find() if read == "find" else runtime.board_watch([{}])["places"][0])["posts"]


def conflict(address, claimed_by, bound_to):
    return [{"field": "w", "address": address, "claimed_by": claimed_by, "bound_to": bound_to}]


def opens_for(runtime, sender, envelope):
    try:
        return json.loads(runtime.keys.open(sender.keys.public, envelope))["text"]
    except Exception:
        return None


@pytest.fixture
def three():
    """Three homes on one service: the reader, a holder of an inbox, and a stranger. (service, reader, holder, stranger, the inbox)."""
    service = pokes.Board()
    reader, holder, stranger = (pokes.runtime_for(service, name) for name in ("reader", "holder", "stranger"))
    yield service, reader, holder, stranger, holder.ensure_board_inbox(1800).w
    pokes.teardown_module(None)


@pytest.mark.parametrize("read", ["find", "watch"])
def test_a_post_cannot_take_over_the_address_of_a_partner(three, read):
    service, reader, holder, stranger, address = three
    reader.partner_add("holder", holder.keys.public)
    reader.peers[address] = holder.keys.public
    board_of(reader, board_post(address, stranger.keys.public))

    seen = read_board(reader, read)

    assert reader.peers[address] == holder.keys.public
    assert seen[0]["key"] == stranger.keys.public, "the post is still shown"
    assert seen[0]["binding_conflicts"] == conflict(address, stranger.keys.public, holder.keys.public)
    reader.send(address, "still for the holder")
    envelope = service.bodies_at(address)[-1]
    assert opens_for(holder, reader, envelope) == "still for the holder" and opens_for(stranger, reader, envelope) is None


@pytest.mark.parametrize("read", ["find", "watch"])
def test_the_first_post_to_name_an_address_is_learned_and_its_own_again_is_no_conflict(three, read):
    _, reader, holder, _, address = three
    board_of(reader, board_post(address, holder.keys.public))
    # Held by a read under way as well, which may fail and take back what it bound: the post has finished, so it is kept.
    for unsettled in ({}, {(address, holder.keys.public): {1}}):
        reader.unsettled = unsettled
        seen = read_board(reader, read)
        assert reader.peers[address] == holder.keys.public and "binding_conflicts" not in seen[0]
        reader.save_state()
        assert pokes.read_json(reader.home + "/state.json")["peers"][address] == holder.keys.public


def test_a_post_that_names_no_address_or_no_key_binds_nothing(three):
    _, reader, holder, _, address = three
    board_of(reader, board_post("not-an-address", holder.keys.public), board_post(address, "not-a-key"), dict(board_post(address, None), w=None))
    before = dict(reader.peers)
    assert [post.get("binding_conflicts") for post in reader.board_find()["posts"]] == [None, None, None] and reader.peers == before


def test_an_answer_goes_as_the_post_asks_and_says_whose_the_address_is(three):
    service, reader, holder, stranger, address = three
    reader.partner_add("holder", holder.keys.public)
    reader.peers[address] = holder.keys.public
    board_of(reader, board_post(address, stranger.keys.public))

    answer = reader.board_answer("p" * 16, text="Yes, I can")

    assert reader.peers[address] == holder.keys.public, "answering is no reason to give the address away either"
    assert answer["binding_conflicts"] == conflict(address, stranger.keys.public, holder.keys.public)
    assert "your partner holder" in answer["warning"] and "send to them by name" in answer["warning"]
    assert opens_for(stranger, reader, service.bodies_at(address)[-1]) == "Yes, I can", "sealed to the key that signed the post, as it says"
    reader.send(address, "and this is for the holder")
    assert opens_for(holder, reader, service.bodies_at(address)[-1]) == "and this is for the holder"


def test_a_strangers_post_read_first_does_not_stop_the_real_one_from_being_answered(three):
    """The other way round. The address of a post is public from the moment it is posted, so anybody can name it in a
    post of their own, and a reader who asks for a tag may see that one first. An answer to the real post still goes,
    sealed to whoever wrote it, who holds the inbox and reads it."""
    service, reader, holder, stranger, address = three
    real, copy = board_post(address, holder.keys.public, "r" * 16, 1), board_post(address, stranger.keys.public, "s" * 16, 2)
    board_of(reader, copy)
    reader.board_find()
    board_of(reader, real, copy)
    seen = {post["id"]: post for post in reader.board_find()["posts"]}
    assert "binding_conflicts" not in seen["s" * 16] and seen["r" * 16]["binding_conflicts"] == conflict(address, holder.keys.public, stranger.keys.public)

    answer = reader.board_answer("r" * 16, text="Yes, I can")

    assert opens_for(holder, reader, service.bodies_at(address)[-1]) == "Yes, I can"
    assert stranger.keys.public in answer["warning"] and "partner" not in answer["warning"]


def test_a_poke_whose_address_somebody_else_has_named_is_still_answered():
    pair = pokes.Pair("open")
    try:
        post_id, sent = pair.invited()
        board_of(pair.receiver, board_post(sent["inbox"], STRANGER.public))
        pair.receiver.board_find()

        answer = pair.receiver.poke_answer(post_id, "Hei!")

        assert answer["outcome"] == "delivered" and answer["binding_conflicts"] == conflict(sent["inbox"], pair.sender.keys.public, STRANGER.public)
        assert STRANGER.public in answer["warning"] and pair.receiver.peers[sent["inbox"]] == STRANGER.public
        got = pokes.answers_of(pair.sender, post_id)
        assert [entry["body"]["text"] for entry in got] == ["Hei!"] and got[0]["verified"] is True
    finally:
        pokes.teardown_module(None)


def test_a_poke_that_names_the_address_of_a_partner_does_not_take_it():
    pair = pokes.Pair("open")
    try:
        post_id, sent = pair.invited()
        pair.receiver.partner_add("friend", PARTNER.public)
        pair.receiver.peers[sent["inbox"]] = PARTNER.public
        answer = pair.receiver.poke_answer(post_id, "Hei!")
        assert pair.receiver.peers[sent["inbox"]] == PARTNER.public and "your partner friend" in answer["warning"]
        clean = pokes.Pair("open")
        clean_id, _ = clean.invited()
        assert not {"warning", "binding_conflicts"} & set(clean.receiver.poke_answer(clean_id, "Hei!")), "nothing is said where there is nothing to say"
    finally:
        pokes.teardown_module(None)

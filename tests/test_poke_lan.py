"""A first contact on the local network, with no service between (step 4 of first contact): a card with a place on the
local network, a poke sent there as one signed datagram, heard and checked by the home that made the card, answered once
over aamio-lan, and read by whoever knocked, whose contact opens with it. Two homes on 127.0.0.1, each with its own
aamio-lan and the discovery add-on; nothing leaves the machine.
"""

import json
import os
import pathlib
import socket
import sys
import threading
import time
from unittest import mock

import pytest

from loopback_ports import free_udp_ports

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
LAN = ROOT / "addons" / "lan" / "src"
DISCOVERY = ROOT / "addons" / "discovery" / "src"
sys.path.insert(0, str(SRC))

from aamio import addon_process, addons, cards, cli, knock  # noqa: E402
from aamio.crypto import Keys, unb64url  # noqa: E402
from aamio.errors import CodedLookupError, CodedRuntimeError, CodedValueError  # noqa: E402
from aamio.runtime import Runtime  # noqa: E402
from aamio.transports import profile_record  # noqa: E402

NOWHERE = "http://127.0.0.1:9"


def lan_variables(port, peer):
    """Each transport on its own port, with no broadcast and no peer named: a frame reaches the other home only at the
    address of a contact, so these tests hold where a contact is reached. peer is the other one's port, named nowhere."""
    return {"AAMIO_LAN_PORT": str(port), "AAMIO_LAN_BIND": "127.0.0.1", "AAMIO_LAN_BROADCAST": "none", "AAMIO_LAN_PEERS": ""}


@pytest.fixture
def meet(tmp_path, monkeypatch):
    """lan and discovery named in AAMIO_ADDONS, their packages on the path a child process gets, the state under tmp_path,
    and three ports: a's transport, b's transport, and the one pokes go to."""
    ports = free_udp_ports(3)
    monkeypatch.syspath_prepend(str(LAN))
    monkeypatch.syspath_prepend(str(DISCOVERY))
    monkeypatch.setenv("AAMIO_ADDONS", "aamio_lan,aamio_discovery")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(SRC), str(LAN), str(DISCOVERY)]))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("AAMIO_DISCOVERY_PORT", str(ports[2]))
    for key in ("AAMIO_LAN_PORT", "AAMIO_LAN_BIND", "AAMIO_LAN_BROADCAST", "AAMIO_LAN_PEERS", "AAMIO_HOST"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(addons, "_home", None)
    monkeypatch.setattr(addons, "_cache", {})
    # The calls of an add-on a minute are counted for the process: each test starts from none.
    monkeypatch.setattr(addon_process, "_limits", {})
    a = Runtime(home=str(tmp_path / "a"), host=NOWHERE, archive=True)
    b = Runtime(home=str(tmp_path / "b"), host=NOWHERE, archive=True)
    a.transport_service().environ = dict(os.environ, **lan_variables(ports[0], ports[1]))
    b.transport_service().environ = dict(os.environ, **lan_variables(ports[1], ports[0]))
    yield a, b, ports
    a.close()
    b.close()


def door_card(b, ports):
    b.scope_new("hall")
    b.poke_door("hall", True)
    card = b.scope_card("hall", via=["lan"])
    assert "v=lan:127.0.0.1:%d" % ports[1] in card["card"], card
    return card


def listening(port, wait=0.5):
    """Whether a socket is bound to this port on loopback, asked without binding it: the system answers a datagram to a
    port nobody holds with port unreachable, which a connected socket reads as an error, and one somebody holds with
    nothing."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.settimeout(wait)
        probe.connect(("127.0.0.1", port))
        probe.send(b"?")
        probe.recv(64)
    except (ConnectionResetError, ConnectionRefusedError):
        return False
    except socket.timeout:
        return True
    finally:
        probe.close()
    return True


_SEES_PORTS = []


def sees_ports():
    """Whether this system says a port nobody holds is closed, tried once on a socket of this process's own: Windows and
    Linux answer a datagram there with port unreachable, and WSL 1 with nothing, where a wait of a few seconds has to do."""
    if not _SEES_PORTS:
        holder = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        holder.bind(("127.0.0.1", 0))
        port = holder.getsockname()[1]
        held = listening(port)
        holder.close()
        _SEES_PORTS.append(held and not listening(port))
    return _SEES_PORTS[0]


def hear_while(b, act, seconds=12):
    """b hears on the poke port for seconds while act runs in this thread, once b's listening is bound. Under load the
    add-on's process can take seconds to start, and a fixed wait of two seconds with a window of six lost the knocks when
    the suites of two runtimes ran at once."""
    heard = {}
    thread = threading.Thread(target=lambda: heard.update(b.poke_hear("127.0.0.1", seconds=seconds)))
    thread.start()
    try:
        port, deadline = b.discovery_port(), time.monotonic() + (60 if sees_ports() else 3)
        while thread.is_alive() and time.monotonic() < deadline and not (sees_ports() and listening(port)):
            time.sleep(0.05)
        done = act()
    finally:
        thread.join(90)
    return heard, done


def test_two_homes_meet_on_the_local_network_with_no_service_between(meet):
    a, b, ports = meet
    card = door_card(b, ports)
    heard, sent = hear_while(b, lambda: a.poke_send(card=card["card"], proof=card["proof"], over="lan", text="Hei, er du der?"))
    post_id = sent["post"]["id"]
    assert sent["post"]["over"] == "lan" and sent["post"]["to"] == "127.0.0.1:%d" % ports[2] and sent["poke"]["reach"] == "lan:127.0.0.1:%d" % ports[0]
    assert (sent["contact"]["role"], sent["contact"]["state"], sent["contact"]["key"], sent["contact"]["lan"]) == ("knocker", "waiting", b.keys.public, None)
    assert [one["id"] for one in heard["pokes"]] == [post_id] and heard["refused"] == {} and heard["heard"] == 1, "three datagrams, one poke"
    shown = b.poke_show(post_id)
    assert shown["contact"]["reply"] == {"available": True, "over": "lan", "reach": "lan:127.0.0.1:%d" % ports[0], "seal_to": a.keys.public}
    assert shown["contact"]["recipient"] == {"mode": "door"} and [one["kind"] for one in shown["contact"]["origins"]] == ["lan"] and shown["text"] == "Hei, er du der?"

    # a runs as serve does, so its transport answers b's ask: it knows b's key from the card it knocked on.
    a.start(require_inbox=False)
    answer = b.poke_answer(post_id, "Ja, her er jeg.")
    assert (answer["over"], answer["outcome"], answer["reused"], answer["reach"]) == ("lan", "delivered", False, "lan:127.0.0.1:%d" % ports[0]), answer
    (theirs,) = b.contact_list()
    assert (theirs["role"], theirs["state"], theirs["key"], theirs["lan"], theirs["w"]) == ("answerer", "open", a.keys.public, "lan:127.0.0.1:%d" % ports[0], None)

    got = a.read(wait=10)
    assert [message["body"]["text"] for message in got] == ["Ja, her er jeg."] and got[0]["from_key"] == b.keys.public and got[0]["encrypted"] is True
    (ours,) = a.contact_list()
    assert (ours["state"], ours["lan"], ours["key"]) == ("open", "lan:127.0.0.1:%d" % ports[1], b.keys.public)
    said = [note for note in a.attention_taken() if note["state"] == "contact_open"]
    assert len(said) == 1 and said[0]["what"].endswith(", on the local network at lan:127.0.0.1:%d." % ports[1])

    # One first answer: the same words again are the same answer, and other words are refused.
    assert b.poke_answer(post_id, "Ja, her er jeg.")["reused"] is True
    with pytest.raises(CodedValueError) as conflict:
        b.poke_answer(post_id, "Noe helt annet.")
    assert conflict.value.error_code == "contact_conflict"
    # Nobody became anyone's partner, and no binding or address of a contact was written for the transports: not even one
    # the list of addresses would leave out, so the file is read as it is.
    for runtime in (a, b):
        assert runtime.partner_list() == [] and runtime.transport_service().config.bindings() == {}
        assert runtime.transport_service().config.addresses() == {}
        kept = os.path.join(runtime.transport_service().config.dir, "addresses.json")
        if os.path.exists(kept):
            with open(kept, encoding="utf-8") as handle:
                assert json.load(handle).get("partners") == {}, "where a contact was heard from is not written down"


def test_where_a_contact_was_heard_from_is_not_written_down(meet):
    """The carrier says where a key was heard from when it comes from somewhere new. A partner's is kept for the next
    start; a contact is no partner, and nothing of it is kept, so nothing is left of it when it ends."""
    a, b, ports = meet
    service = a.transport_service()
    assert a.partner_by_key(b.keys.public) is None
    service._heard("lan", unb64url(b.keys.public), "lan:127.0.0.1:%d" % ports[1])
    kept = os.path.join(service.config.dir, "addresses.json")
    if os.path.exists(kept):
        with open(kept, encoding="utf-8") as handle:
            assert json.load(handle).get("partners") == {}
    assert service.config.addresses() == {}


def test_an_answer_the_other_machine_does_not_take_goes_nowhere_and_holds_no_contact(meet):
    a, b, ports = meet
    card = door_card(b, ports)
    heard, sent = hear_while(b, lambda: a.poke_send(card=card["card"], proof=card["proof"], over="lan"))
    post_id = sent["post"]["id"]
    assert [one["id"] for one in heard["pokes"]] == [post_id]
    # a is not running, so nothing answers b's ask on the local network; a short budget, as a wake round has, waits less.
    b.work_budget = 3
    with pytest.raises(CodedRuntimeError) as nothing:
        b.poke_answer(post_id, "Hallo?")
    assert nothing.value.error_code == "carry_not_sent" and "no contact is held for it" in str(nothing.value)
    assert b.contact_list() == []
    mark = b.effects[next(key for key, value in b.effects.items() if isinstance(value, dict) and value.get("post_id") == post_id)]
    assert (mark["outcome"], mark["over"], mark["message_id"]) == ("never_sent", "lan", None)


def test_hear_takes_in_only_what_it_checked_here(meet, monkeypatch):
    a, b, ports = meet
    monkeypatch.setattr(b.client, "board", NOWHERE)  # poke_list asks the board for the pokes of a door too
    card = door_card(b, ports)
    stranger = Keys(bytes(range(64, 96)))
    now = int(time.time())

    def made(keys=a.keys, on=card["card"], made_at=now, ttl=1800, reach="lan:127.0.0.1:%d" % ports[0]):
        return knock.make(keys, on, reach, "Hei", "Hallo", made_at, ttl).decode("utf-8")

    other_card = b.scope_card(b.scope_new("kitchen")["name"], via=["lan"])["card"]
    a.scope_new("porch")
    not_ours = a.scope_card("porch")["card"]
    tampered = made().replace("Hallo", "Hallå")
    knocks = [made(), made(), made(on=other_card), made(made_at=now - 4000), made(made_at=now + 3600), tampered, made(keys=b.keys), "AK1\nnot json\n" + "s" * 86,
              made(keys=stranger, on=not_ours), made(keys=stranger)]
    monkeypatch.setattr(b, "_discovery_call", lambda name, arguments: {"status": "heard", "cards": [], "knocks": [{"knock": text, "heard_from": ["127.0.0.1:1"]} for text in knocks],
                                                                       "bound": ["127.0.0.1:%d" % ports[2]], "seconds": 1})
    said = b.poke_hear("127.0.0.1")
    # Whoever holds the card may knock, as on the board: the door it is for is the gate, and the key that knocks any key.
    assert said["heard"] == len(knocks) and sorted(one["hash_prefix"] for one in said["pokes"]) == sorted([a.keys.hash[:8], stranger.hash[:8]]), said["pokes"]
    assert said["refused"] == {"not_a_door": 1, "knock_expired": 1, "knock_ahead": 1, "bad_signature": 1, "own_knock": 1, "invalid_knock": 1, "not_our_card": 1}, said["refused"]
    assert sorted(one["id"] for one in b.poke_list()["pokes"]) == sorted(one["id"] for one in said["pokes"]), "a poke heard twice is kept once"
    again = b.poke_hear("127.0.0.1")
    assert again["pokes"] == [] and again["refused"] == said["refused"], "heard again, nothing new is kept"


class Stopped(BaseException):
    """The process stopped: what a kill or a crash is to the code that was running."""


def test_an_answer_whose_home_stopped_while_it_was_sent_is_never_made_again(meet, monkeypatch):
    """The bytes are in the carrier's outbox from the moment the transport is called, and go after a restart: a home that
    stopped while it sent knows only that the answer may have gone, and makes no second one."""
    a, b, ports = meet
    card = door_card(b, ports)
    now = int(time.time())
    text = knock.make(a.keys, card["card"], "lan:127.0.0.1:%d" % ports[0], "Hei", "Hallo", now, 1800).decode("utf-8")
    monkeypatch.setattr(b, "_discovery_call", lambda name, arguments: {"status": "heard", "cards": [], "knocks": [{"knock": text, "heard_from": ["127.0.0.1:1"]}],
                                                                       "bound": ["127.0.0.1:%d" % ports[2]], "seconds": 1})
    (poke,) = b.poke_hear("127.0.0.1")["pokes"]
    service = b.transport_service()
    calls = []

    def stops(*args, **kwargs):
        calls.append(args)
        raise Stopped()

    monkeypatch.setattr(service, "send", stops)
    with pytest.raises(Stopped):
        b.poke_answer(poke["id"], "Ja, her er jeg.")
    # As after a restart: what effects.json kept is all there is.
    b.effects = b._load_json("effects.json", {})
    again = b.poke_answer(poke["id"], "Ja, her er jeg.")
    assert len(calls) == 1, "the transport was called once, and never again for this poke"
    assert (again["outcome"], again["reused"], again["over"], again["message_id"]) == ("attempted", True, "lan", None), again
    assert "whether it went is unknown" in again["note"]
    with pytest.raises(CodedValueError) as conflict:
        b.poke_answer(poke["id"], "Andre ord.")
    assert conflict.value.error_code == "contact_conflict" and len(calls) == 1
    (held,) = b.contact_list()
    assert (held["role"], held["key"], held["lan"]) == ("answerer", a.keys.public, "lan:127.0.0.1:%d" % ports[0]), "it may have gone, so the contact stays"


def test_an_answer_the_transport_refused_before_anything_went_tries_once_more_with_the_same_words(meet, monkeypatch):
    a, b, ports = meet
    card = door_card(b, ports)
    text = knock.make(a.keys, card["card"], "lan:127.0.0.1:%d" % ports[0], "Hei", "Hallo", int(time.time()), 1800).decode("utf-8")
    monkeypatch.setattr(b, "_discovery_call", lambda name, arguments: {"status": "heard", "cards": [], "knocks": [{"knock": text, "heard_from": ["127.0.0.1:1"]}],
                                                                       "bound": ["127.0.0.1:%d" % ports[2]], "seconds": 1})
    (poke,) = b.poke_hear("127.0.0.1")["pokes"]
    service = b.transport_service()
    calls = []

    def answers(pk, content, wait, stretch):
        calls.append(content)
        if len(calls) == 1:
            raise CodedRuntimeError("carry_not_sent", "the partner did not answer on lan within 30 seconds, so nothing was sent.")
        assert b.lan_routes_now() == {a.keys.public: "lan:127.0.0.1:%d" % ports[0]}, "the transport knows the key while the answer goes"
        return {"via": "lan", "profile": "sealed", "mark": "%s:1:1" % a.keys.public_raw.hex(), "status": "confirmed", "sha256": "0" * 64, "bytes": 1, "sealed": True,
                "waited": 0, "ended": None}

    monkeypatch.setattr(service, "send", answers)
    with pytest.raises(CodedRuntimeError) as nothing:
        b.poke_answer(poke["id"], "Ja, her er jeg.")
    assert nothing.value.error_code == "carry_not_sent" and b.contact_list() == [] and b.lan_routes_now() == {}
    with pytest.raises(CodedValueError) as conflict:
        b.poke_answer(poke["id"], "Andre ord.")
    assert conflict.value.error_code == "contact_conflict" and len(calls) == 1, "the first words hold the poke's one answer"
    went = b.poke_answer(poke["id"], "Ja, her er jeg.")
    assert (went["outcome"], went["reused"], len(calls)) == ("delivered", False, 2) and calls[0] == calls[1]
    assert b.poke_answer(poke["id"], "Ja, her er jeg.")["reused"] is True and len(calls) == 2
    (held,) = b.contact_list()
    assert held["state"] == "open" and held["ends_in"] <= 3600


def test_an_answer_on_the_local_network_is_the_same_one_when_the_board_has_another_name(meet, monkeypatch):
    # A review of 14 December 2026: the mark of a first answer is kept under a key that holds the board's address as the
    # process was given it. Under another name for the same board the mark was not found, and a second answer was made.
    a, b, ports = meet
    card = door_card(b, ports)
    text = knock.make(a.keys, card["card"], "lan:127.0.0.1:%d" % ports[0], "Hei", "Hallo", int(time.time()), 1800).decode("utf-8")
    monkeypatch.setattr(b, "_discovery_call", lambda name, arguments: {"status": "heard", "cards": [], "knocks": [{"knock": text, "heard_from": ["127.0.0.1:1"]}],
                                                                       "bound": ["127.0.0.1:%d" % ports[2]], "seconds": 1})
    (poke,) = b.poke_hear("127.0.0.1")["pokes"]
    service = b.transport_service()
    calls = []

    def answers(pk, content, wait, stretch):
        calls.append(content)
        if len(calls) == 1:
            raise CodedRuntimeError("carry_not_sent", "the partner did not answer on lan within 30 seconds, so nothing was sent.")
        return {"via": "lan", "profile": "sealed", "mark": "%s:1:1" % a.keys.public_raw.hex(), "status": "confirmed", "sha256": "0" * 64, "bytes": 1, "sealed": True,
                "waited": 0, "ended": None}

    monkeypatch.setattr(service, "send", answers)
    with pytest.raises(CodedRuntimeError) as nothing:
        b.poke_answer(poke["id"], "Ja, her er jeg.")
    assert nothing.value.error_code == "carry_not_sent"
    (made_under,) = [key for key, mark in b.effects.items() if mark.get("action_kind") == "contact_reply"]
    monkeypatch.setattr(b.client, "board", b.client.board + ":443")
    with pytest.raises(CodedValueError) as conflict:
        b.poke_answer(poke["id"], "Andre ord.")
    assert conflict.value.error_code == "contact_conflict" and len(calls) == 1, "the first words hold the poke's one answer under any name"
    went = b.poke_answer(poke["id"], "Ja, her er jeg.")
    assert (went["outcome"], went["reused"], len(calls), went["action_id"]) == ("delivered", False, 2, made_under) and calls[0] == calls[1]
    assert [key for key, mark in b.effects.items() if mark.get("action_kind") == "contact_reply"] == [made_under], "one mark, under the key it was made under"
    assert b.poke_answer(poke["id"], "Ja, her er jeg.")["reused"] is True and len(calls) == 2


def test_a_poke_over_the_local_network_needs_a_card_with_a_place_there_and_a_transport_here(meet):
    a, b, ports = meet
    b.scope_new("hall")
    b.poke_door("hall", True)
    plain = b.scope_card("hall")
    with pytest.raises(CodedValueError) as nowhere:
        a.poke_send(card=plain["card"], proof=plain["proof"], over="lan")
    assert nowhere.value.error_code == "card_not_on_lan"
    with pytest.raises(CodedValueError) as alone:
        a.poke_send(to=b.keys.hash[:8], over="lan")
    assert alone.value.error_code == "invalid_poke"
    with pytest.raises(CodedValueError) as other:
        a.poke_send(card=plain["card"], proof=plain["proof"], over="bt")
    assert other.value.error_code == "invalid_poke"
    assert a.contact_list() == [], "nothing was sent, so nobody is in contact"


# ------------------------------------------------------------- what the review of 12 December 2026 found

def test_a_home_started_again_before_the_answer_came_takes_it(meet, tmp_path):
    """The home that knocked is closed and opened again, and nothing asks for its contacts before the answer comes: the
    transport reads them itself, and the answer is taken."""
    a, b, ports = meet
    card = door_card(b, ports)
    heard, sent = hear_while(b, lambda: a.poke_send(card=card["card"], proof=card["proof"], over="lan", text="Hei"))
    post_id = sent["post"]["id"]
    assert [one["id"] for one in heard["pokes"]] == [post_id]
    a.close()
    again = Runtime(home=str(tmp_path / "a"), host=NOWHERE, archive=True)
    try:
        again.transport_service().environ = dict(os.environ, **lan_variables(ports[0], ports[1]))
        again.start(require_inbox=False)
        answer = b.poke_answer(post_id, "Hei!")
        got = again.read(wait=10)
        assert answer["outcome"] == "delivered" and [message["body"]["text"] for message in got] == ["Hei!"], answer
        (ours,) = again.contact_list()
        assert (ours["state"], ours["lan"]) == ("open", "lan:127.0.0.1:%d" % ports[1])
    finally:
        again.close()


def test_an_answer_cut_after_its_receipt_is_not_made_again_after_a_restart(meet, tmp_path):
    a, b, ports = meet
    card = door_card(b, ports)
    heard, sent = hear_while(b, lambda: a.poke_send(card=card["card"], proof=card["proof"], over="lan", text="Hei"))
    post_id = sent["post"]["id"]
    assert [one["id"] for one in heard["pokes"]] == [post_id]
    a.start(require_inbox=False)
    keep = b._lan_mark

    def cut(action, mark):
        if mark.get("outcome") == "delivered":
            raise KeyboardInterrupt()
        keep(action, mark)

    b._lan_mark = cut
    with pytest.raises(KeyboardInterrupt):
        b.poke_answer(post_id, "Her er jeg")
    assert [message["body"]["text"] for message in a.read(wait=10)] == ["Her er jeg"]
    b.close()
    newer = Runtime(home=str(tmp_path / "b"), host=NOWHERE, archive=True)
    try:
        newer.transport_service().environ = dict(os.environ, **lan_variables(ports[1], ports[0]))
        again = newer.poke_answer(post_id, "Her er jeg")
        assert (again["reused"], again["outcome"]) == (True, "attempted") and a.read(wait=4) == []
    finally:
        newer.close()


def test_only_a_poke_sent_on_the_local_network_opens_a_way_in_there(meet):
    """A card used on the board names a place on the local network, and that is its word, never a route: only a poke
    sent there waits on it, and only until its answer comes some other way. The time is told again at each asking."""
    a, b, ports = meet
    place = "lan:127.0.0.1:%d" % ports[1]
    now = [time.time(), time.monotonic()]
    a.contact_clock = lambda: (now[0], now[1], "the-same-boot")
    a._contact_hold("a" * 32, "knocker", "", key=b.keys.public, expect={"key": b.keys.public}, via=[place], card=True)
    assert a.lan_routes_now() == {} and a.transport_service().bound() is False
    a._contact_hold("b" * 32, "knocker", "", key=b.keys.public, expect={"key": b.keys.public}, w="w7sender2inbox3addr4", pending_lan=place, via=[place], card=True)
    assert a.lan_routes_now() == {}, "answered at a reply address on the service, it is reached there"
    a._contact_hold("c" * 32, "knocker", "", key=b.keys.public, expect={"key": b.keys.public}, pending_lan=place, via=[place], card=True)
    assert a.lan_routes_now() == {b.keys.public: place} and a.transport_service().bound() is True
    (waiting,) = [one for one in a.contact_list() if one["id"] == "c" * 32]
    assert (waiting["state"], waiting["lan"]) == ("waiting", None)
    now[0] += 3601
    now[1] += 3601
    assert a.lan_routes_now() == {}, "over when its contact is, without the contacts being read again"


def test_a_poke_that_may_have_gone_keeps_the_way_back_and_one_that_surely_did_not_does_not(meet, monkeypatch):
    a, b, ports = meet
    card = door_card(b, ports)

    def lost(name, arguments):
        raise CodedRuntimeError("addon_failed", "the add-on stopped before it answered")

    monkeypatch.setattr(a, "_discovery_call", lost)
    with pytest.raises(CodedRuntimeError):
        a.poke_send(card=card["card"], proof=card["proof"], over="lan")
    (kept,) = a.contact_list()
    assert kept["role"] == "knocker" and a.lan_routes_now() == {b.keys.public: "lan:127.0.0.1:%d" % ports[1]}

    def nothing(name, arguments):
        error = CodedRuntimeError("not_sent", "no datagram left this machine")
        error.nothing_went = True
        raise error

    monkeypatch.setattr(a, "_discovery_call", nothing)
    with pytest.raises(CodedRuntimeError):
        a.poke_send(card=card["card"], proof=card["proof"], over="lan", text="En gang til")
    assert [one["id"] for one in a.contact_list()] == [kept["id"]], "the one that surely went nowhere is taken out, and only that one"


@pytest.mark.parametrize("said, code, nothing", [
    ({"result": {"status": "invalid", "reason": "invalid_to", "fix": "to is ..."}, "exit_code": 2}, "invalid_to", True),
    ({"result": {"status": "unreachable", "reason": "not_sent", "fix": "...", "datagrams": 0}, "exit_code": 5}, "not_sent", True),
    ({"result": {"status": "unreachable", "reason": "partial_send", "fix": "...", "datagrams": 2}, "exit_code": 5}, "partial_send", False),
    ({"result": {"status": "unreachable", "reason": "not_sent", "fix": "..."}, "exit_code": 5}, "not_sent", False),
    ({"result": {"status": "unreachable", "reason": "addon_failed", "fix": "it stopped", "addon": "discovery"}, "exit_code": 5}, "addon_failed", False),
    ({"raw": b"no json", "exit_code": 1}, "discovery_failed", False),
])
def test_only_what_the_add_on_says_itself_is_sure_to_have_gone_nowhere(meet, monkeypatch, said, code, nothing):
    a, b, ports = meet
    monkeypatch.setattr(addon_process, "run", lambda *args, **kwargs: said)
    with pytest.raises(CodedRuntimeError) as failed:
        a._discovery_call("knock", {"knock": "AK1", "to": "127.0.0.1"})
    assert (failed.value.error_code, failed.value.nothing_went) == (code, nothing)
    monkeypatch.setattr(addon_process, "run", lambda *args, **kwargs: {"result": {"status": "sent", "to": "127.0.0.1:1", "datagrams": 3}, "exit_code": 0})
    assert a._discovery_call("knock", {"knock": "AK1", "to": "127.0.0.1"})["datagrams"] == 3


def test_a_contact_is_sealed_whatever_a_profile_here_of_that_name_says(meet):
    a, b, ports = meet
    service = b.transport_service()
    service.config.add_profile(profile_record("sealed", mode="readable"))
    b._contact_hold("s" * 32, "answerer", "", key=a.keys.public, lan="lan:127.0.0.1:%d" % ports[0])
    route = service.route_of(unb64url(a.keys.public))
    assert route["contact"] is True and service.profile_for(unb64url(a.keys.public))["mode"] == "sealed"


def test_a_message_that_opens_a_contact_waits_when_the_contact_cannot_be_written(meet, monkeypatch):
    a, b, ports = meet
    card = door_card(b, ports)
    heard, sent = hear_while(b, lambda: a.poke_send(card=card["card"], proof=card["proof"], over="lan"))
    post_id = sent["post"]["id"]
    a.start(require_inbox=False)
    seen = []
    real = a._carried_contact

    def not_kept_once(entry):
        seen.append(entry["mark"])
        return False if len(seen) == 1 else real(entry)

    monkeypatch.setattr(a, "_carried_contact", not_kept_once)
    assert b.poke_answer(post_id, "Her er jeg")["outcome"] == "delivered"
    assert a.read(wait=10) == []
    got = a.read(wait=5)
    assert [message["body"]["text"] for message in got] == ["Her er jeg"] and seen[0] == seen[1] and len(seen) == 2


def met_on_lan(meet):
    """Two homes that met on the local network: a knocked on b's card, b heard it and answered over aamio-lan, and a read
    the answer, so both hold the contact there. Both run as serve does, so a step over aamio-lan reaches them."""
    a, b, ports = meet
    card = door_card(b, ports)
    heard, sent = hear_while(b, lambda: a.poke_send(card=card["card"], proof=card["proof"], over="lan", text="Hei"))
    post_id = sent["post"]["id"]
    assert [one["id"] for one in heard["pokes"]] == [post_id]
    a.start(require_inbox=False)
    b.start(require_inbox=False)
    assert b.poke_answer(post_id, "Ja")["outcome"] == "delivered"
    assert [message["body"]["text"] for message in a.read(wait=10)] == ["Ja"]
    for runtime in (a, b):
        runtime.attention_taken()
    return a, b, ports, post_id


def lan_taken(runtime, wait=10):
    """The steps of a pairing that came over aamio-lan, as a read hands them over."""
    return [entry["body"]["data"]["aamio_pair"]["taken"] for entry in runtime.read(wait=wait)
            if isinstance(entry.get("body"), dict) and isinstance(entry["body"].get("data"), dict) and "aamio_pair" in entry["body"]["data"]]


def kept_pair(runtime, post_id):
    with open(os.path.join(runtime.home, "contacts.json"), encoding="utf-8") as handle:
        return next(one for one in json.load(handle)["contacts"] if one["id"] == post_id).get("pair")


def reopened(runtime, ports, mine, theirs):
    """The same home after its process stopped and started again, with its transport on its own port as before."""
    runtime.close()
    again = Runtime(home=runtime.home, host=NOWHERE, archive=True)
    again.transport_service().environ = dict(os.environ, **lan_variables(ports[mine], ports[theirs]))
    return again


def paired_on(first, second, post_id):
    """The rest of a pairing over aamio-lan from where first has asked and second has taken it: the number, the digits and
    both yeses, and the partner written on both sides."""
    assert second.poke_pair(post_id)["did"] == "joined" and lan_taken(first) == ["answered"]
    code = first.poke_pair(post_id)["contact"]["pair"]["code"]
    assert lan_taken(second) == ["code"]
    assert first.poke_pair(post_id, code=code, name="kari")["did"] == "said_yes" and lan_taken(second) == ["heard_yes"]
    assert second.poke_pair(post_id, code=code, name="ola")["did"] == "said_yes"
    assert lan_taken(first) == ["agreed"]
    assert [p["name"] for p in first.partner_list()] == ["kari"] and [p["name"] for p in second.partner_list()] == ["ola"]
    assert kept_pair(first, post_id)["state"] == kept_pair(second, post_id)["state"] == "done"


@pytest.mark.parametrize("starter", ["knocker", "answerer"])
def test_two_homes_that_met_on_the_local_network_pair_over_it(meet, starter):
    """Step 4c: the steps of poke pair go over aamio-lan to a contact with no reply address at the service, the six digits
    are said on both sides, and both become partners bound to aamio-lan, the one knocked on to where the poke came from.
    The one knocked on ran as serve before it answered, and what came over the transport after was handed over all the
    same."""
    a, b, ports, post_id = met_on_lan(meet)
    first, second = (a, b) if starter == "knocker" else (b, a)
    asked = first.poke_pair(post_id)
    out = kept_pair(first, post_id)["out"]
    assert asked["did"] == "asked" and "lan" not in asked and "outbox" not in asked
    assert (out["step"], out["over"], out["delivered"], out["tries"], out["status"]) == ("commit", "lan", True, [out["id"]], "confirmed")
    assert lan_taken(second) == ["asked"]
    paired_on(first, second, post_id)
    for runtime, other, port in ((a, b, ports[1]), (b, a, ports[0])):
        config = runtime.transport_service().config
        assert [route["transport"] for route in config.routes(other.keys.public)] == ["lan"]
        assert config.addresses()[other.keys.public]["lan"]["address"] == "lan:127.0.0.1:%d" % port, "bound to where the other is reached"


def test_a_step_the_other_machine_did_not_take_goes_again_at_the_next_poke_pair(meet):
    """A step over aamio-lan reaches the other side only while its aamio runs: with it stopped, nothing went, the pairing
    says how to send it again, and the next poke pair sends it once the other machine runs again."""
    a, b, ports, post_id = met_on_lan(meet)
    b.close()
    a.work_budget = 3
    with pytest.raises(CodedRuntimeError) as failed:
        a.poke_pair(post_id)
    assert failed.value.error_code == "carry_not_sent" and "aamio poke pair %s sends it again" % post_id in str(failed.value)
    assert kept_pair(a, post_id)["out"] == {"step": "commit", "id": None}, "nothing went, and nothing of a try is kept"
    b = reopened(b, ports, 1, 0)
    a.work_budget = None
    try:
        b.start(require_inbox=False)
        assert a.poke_pair(post_id)["did"] == "sent_again" and lan_taken(b) == ["asked"]
        paired_on(a, b, post_id)
    finally:
        b.close()


@pytest.mark.parametrize("cut", ["before_the_pairing_wrote_it", "while_the_receipt_was_waited_for"])
def test_a_stop_around_a_step_on_the_local_network_makes_one_partner_on_each_side(meet, cut):
    """A stop right after the carrier took the step and before the pairing wrote its mark sends the step once more as a
    new message, which the other side takes as the same; a stop while its receipt was waited for sends nothing more. Each
    counted: the messages that carried the step, their marks, and the partners (a review of 13 December 2026)."""
    a, b, ports, post_id = met_on_lan(meet)
    service = a.transport_service()
    marks = []

    def stopped(pk, content, wait=30, stretch=False, queued=None):
        def stop(mark):
            marks.append(mark)
            if cut == "while_the_receipt_was_waited_for":
                queued(mark)
            raise KeyboardInterrupt()

        return type(service).send(service, pk, content, wait=wait, stretch=stretch, queued=stop)

    service.send = stopped
    try:
        with pytest.raises(KeyboardInterrupt):
            a.poke_pair(post_id)
    finally:
        del service.send
    out = kept_pair(a, post_id)["out"]
    assert (out["id"] is None) is (cut == "before_the_pairing_wrote_it")
    # The carrier has the message, and a, which runs as serve, sends it: b takes it.
    assert lan_taken(b) == ["asked"]
    a = reopened(a, ports, 0, 1)
    try:
        a.start(require_inbox=False)
        again = a.poke_pair(post_id)
        out = kept_pair(a, post_id)["out"]
        if cut == "before_the_pairing_wrote_it":
            assert again["did"] == "sent_again" and lan_taken(b) == ["same"], "the step went once more, and was taken as the same"
            assert len(set(marks + out["tries"])) == 2 and out["delivered"] is True
        else:
            assert again["did"] == "nothing" and lan_taken(b, wait=2) == [], "its receipt came, and nothing more went"
            assert out["tries"] == marks and out["delivered"] is True
        paired_on(a, b, post_id)
        assert len(a.partner_list()) == len(b.partner_list()) == 1
    finally:
        a.close()


def test_an_answer_whose_outcome_was_open_is_asked_of_the_carrier_before_a_pairing(meet):
    """The one knocked on pairs only once its answer has reached them. An answer on the local network whose receipt came
    after its send returned is asked of the carrier again, and its mark becomes delivered; one the carrier knows nothing
    of keeps the pairing from starting, and says why."""
    a, b, ports, post_id = met_on_lan(meet)
    action, mark = next((key, value) for key, value in b.effects.items() if isinstance(value, dict) and value.get("post_id") == post_id and value.get("over") == "lan")
    b.effects[action] = dict(mark, outcome="unknown", message_id="00" * 32 + ":" + "00" * 16 + ":1")
    with pytest.raises(CodedValueError) as held:
        b.poke_pair(post_id)
    assert held.value.error_code == "pair_not_open" and "on the local network" in str(held.value) and lan_taken(a, wait=2) == []
    b.effects[action] = dict(mark, outcome="unknown")
    assert b.poke_pair(post_id)["did"] == "asked" and b.effects[action]["outcome"] == "delivered"
    assert lan_taken(a) == ["asked"]
    paired_on(b, a, post_id)


def test_on_the_command_line(meet, tmp_path, capsys):
    a, b, ports = meet

    def command(*words):
        code = cli.main(["--home", str(tmp_path / "c"), "--host", NOWHERE, "--no-archive"] + list(words))
        return code, json.loads(capsys.readouterr().out)

    code, said = command("poke", "hear", "--bind", "127.0.0.1", "--seconds", "1")
    assert code == 0 and (said["heard"], said["pokes"], said["refused"]) == (0, [], {}) and "No new poke" in said["note"]
    code, said = command("poke", "send", "--to", b.keys.hash[:8], "--over", "lan")
    assert code == 1 and said["error_code"] == "invalid_poke"
    # Whether this machine's clock is trusted: shown when nothing is given, and said by its owner (step 4d).
    assert command("poke", "clock")[1]["clock"] == "trusted"
    code, said = command("poke", "clock", "untrusted")
    assert code == 0 and said["clock"] == "untrusted" and "from when it came" in said["note"]
    assert command("poke", "clock")[1]["clock"] == "untrusted"
    assert command("poke", "clock", "trusted")[1]["clock"] == "trusted"


def heard_as(runtime, ports, texts):
    """What aamio-discovery hears, as given: the knocks in texts, each once."""
    return lambda name, arguments: {"status": "heard", "cards": [], "knocks": [{"knock": text, "heard_from": ["127.0.0.1:1"]} for text in texts],
                                    "bound": ["127.0.0.1:%d" % ports[2]], "seconds": 1}


def test_a_machine_whose_clock_is_not_trusted_counts_a_poke_from_when_it_came(meet, monkeypatch):
    """Step 4d of first contact: with aamio poke clock untrusted, the time a poke carries is the sender's clock and judged
    by none here, so the poke lives its time from when it came. The card it knocks on was made here, by this clock, and
    must not have ended by it. Without the owner saying so, the same pokes are turned down as before."""
    a, b, ports = meet
    card = door_card(b, ports)
    now = int(time.time())

    def made(made_at, ttl=600):
        return knock.make(a.keys, card["card"], "lan:127.0.0.1:%d" % ports[0], "Hei", "Hallo", made_at, ttl).decode("utf-8")

    texts = [made(now - 4000), made(now + 3600)]
    monkeypatch.setattr(b, "_discovery_call", heard_as(b, ports, texts))
    assert b.poke_hear("127.0.0.1")["refused"] == {"knock_expired": 1, "knock_ahead": 1}, "a clock that is trusted judges the time a poke carries"

    assert b.poke_clock()["clock"] == "trusted"
    said = b.poke_clock("untrusted")
    assert said["clock"] == "untrusted" and "from when it came" in said["note"]
    with pytest.raises(CodedValueError) as wrong:
        b.poke_clock("sometimes")
    assert wrong.value.error_code == "invalid_clock"
    said = b.poke_hear("127.0.0.1")
    assert said["refused"] == {} and len(said["pokes"]) == 2 and "since this machine's clock is not trusted" in said["note"], said
    for one in said["pokes"]:
        # The listening's length is rounded up, so a poke never lives longer than it asked: a second less at most.
        assert now + 599 <= b.pokes.record(one["id"])["expire_at"] <= int(time.time()) + 600, "its time counted from when it came"

    # Every write of pokes.json keeps what the owner said.
    b.poke_listen(False)
    with open(os.path.join(b.home, "pokes.json"), encoding="utf-8") as handle:
        assert json.load(handle)["clock"] == "untrusted"
    assert b.poke_clock()["clock"] == "untrusted"

    # The card was made by this clock: once it has ended by it, no poke comes through it, whatever the poke says.
    expires = cards.read(card["card"])["expires_at"]
    texts[:] = [made(expires - 30)]
    with mock.patch.object(time, "time", return_value=expires + 5):
        assert b.poke_hear("127.0.0.1")["refused"] == {"card_expired": 1}, "the card has ended by the clock that made it"

    b.poke_clock("trusted")
    texts[:] = [made(now - 4000), made(now + 3600)]
    assert b.poke_hear("127.0.0.1")["refused"] == {"knock_expired": 1, "knock_ahead": 1}, "trusted again, it judges as before"


def test_a_card_ended_by_this_clock_is_knocked_on_over_the_local_network_only_when_the_clock_is_not_trusted(meet, monkeypatch):
    """The machine that made the card judges its end by its own clock, so one whose owner does not trust its clock leaves
    it to that machine on the local network. Through the board the card is judged here as before."""
    a, b, ports = meet
    card = door_card(b, ports)
    expires = cards.read(card["card"])["expires_at"]
    calls = []

    def call(name, arguments):
        calls.append(name)
        return {"status": "sent", "to": "127.0.0.1:%d" % ports[2], "datagrams": 3}

    monkeypatch.setattr(a, "_discovery_call", call)
    with mock.patch.object(time, "time", return_value=expires + 60):
        with pytest.raises(CodedValueError) as ended:
            a.poke_send(card=card["card"], proof=card["proof"], over="lan", text="Hei")
        assert ended.value.error_code == "card_expired" and calls == []
        a.poke_clock("untrusted")
        with pytest.raises(CodedValueError) as board:
            a.poke_send(card=card["card"], proof=card["proof"], text="Hei")
        assert board.value.error_code == "card_expired" and calls == [], "through the board the end is judged here"
        said = a.poke_send(card=card["card"], proof=card["proof"], over="lan", text="Hei")
    assert calls == ["knock"] and said["post"]["over"] == "lan" and "clock is not trusted" in said["poke"]["note"], said


def test_poke_hear_tells_the_add_on_whether_the_clock_is_trusted(meet, monkeypatch):
    """The add-on hears the cards as well, and judges their end only when the core does not say its clock is untrusted."""
    a, b, ports = meet
    told = []

    def run(manifest, kind, name, arguments, **rest):
        told.append((name, rest.get("clock_untrusted")))
        return {"result": {"status": "nothing_heard", "cards": [], "bound": ["127.0.0.1:%d" % ports[2]], "seconds": 1}, "exit_code": 3, "is_error": False}

    monkeypatch.setattr(addon_process, "run", run)
    b.poke_hear("127.0.0.1")
    b.poke_clock("untrusted")
    b.poke_hear("127.0.0.1")
    assert told == [("listen", False), ("listen", True)]


def test_two_machines_whose_clocks_stand_near_1970_meet_on_the_local_network(meet, monkeypatch):
    """A machine with no clock starts at 1970, and its card ends at a time of a few digits, written as nine, which every
    reader takes. With the clock not trusted on both, a poke goes from one to the other on the local network and is kept
    (a review of 13 December 2026)."""
    a, b, ports = meet
    sent = []
    monkeypatch.setattr(a, "_discovery_call", lambda name, arguments: sent.append(arguments["knock"]) or {"status": "sent", "to": "127.0.0.1:%d" % ports[2], "datagrams": 3})
    monkeypatch.setattr(b, "_discovery_call", heard_as(b, ports, sent))
    with mock.patch.object(time, "time", return_value=5.0):
        card = door_card(b, ports)
        assert "t=000003605" in card["card"] and cards.read(card["card"])["expires_at"] == 3605, card["card"]
        assert cards.check(card["card"], card["proof"], None) == "verified" and cards.check(card["card"], card["proof"], 3605) == "expired"
        for runtime in (a, b):
            runtime.poke_clock("untrusted")
        a.poke_send(card=card["card"], proof=card["proof"], over="lan", text="Hei")
        said = b.poke_hear("127.0.0.1")
    assert len(sent) == 1 and said["refused"] == {} and len(said["pokes"]) == 1, said


@pytest.mark.parametrize("jump", [0, -600, 600], ids=["steady", "set_back", "set_forward"])
def test_on_a_machine_whose_clock_is_not_trusted_a_poke_counts_from_when_the_add_on_heard_it(meet, monkeypatch, jump):
    """A poke heard at the start of a long listening is not given the time the listening ended: it counts from when the
    add-on heard it, counted back from the end by the steady clock to before the listening began, and one the add-on gives
    no time for counts from the start. One whose time ran out while the listening went on is turned down. A calendar clock
    set while the listening went on moves nothing, and when it came is kept with the poke (a review of 13 December 2026)."""
    a, b, ports = meet
    card = door_card(b, ports)
    b.poke_clock("untrusted")
    wall, steady = [float(int(time.time()))], [5000.0]
    start = int(wall[0])

    def made(words, ttl):
        return knock.make(a.keys, card["card"], "lan:127.0.0.1:%d" % ports[0], "Hei", words, start, ttl).decode("utf-8")

    knocks = [(made("tidlig", 60), 2000), (made("sent", 60), 30500), (made("uten tid", 600), None)]

    def listened(name, arguments):
        steady[0] += 65
        wall[0] += 65 + jump
        return {"status": "heard", "cards": [], "bound": ["127.0.0.1:%d" % ports[2]], "seconds": 60,
                "knocks": [dict({"knock": text, "heard_from": ["127.0.0.1:1"]}, **({"heard_after_ms": after} if after is not None else {})) for text, after in knocks]}

    monkeypatch.setattr(b, "_discovery_call", listened)
    with mock.patch.object(time, "time", lambda: wall[0]), mock.patch.object(time, "monotonic", lambda: steady[0]):
        said = b.poke_hear("127.0.0.1")
        kept = {}
        for one in said["pokes"]:
            record = b.pokes.record(one["id"])
            kept[record["text"]] = (record["came"], record["expire_at"])
    now = start + 65 + jump
    assert said["refused"] == {"knock_expired": 1} and kept == {"sent": (now - 35, now + 25), "uten tid": (now - 65, now + 535)}, (said["refused"], kept, now)


def test_a_late_yes_after_a_stop_is_said_as_a_step_of_a_pairing_that_is_over(meet):
    """A stop right after the carrier took the last yes, before the pairing wrote its mark: the other side became a partner
    on that yes, and the yes that goes again at the next poke pair comes from a partner. It is looked at as a step, said as
    one of a pairing that is over, and is no ordinary message (a review of 13 December 2026)."""
    a, b, ports, post_id = met_on_lan(meet)
    assert a.poke_pair(post_id)["did"] == "asked" and lan_taken(b) == ["asked"]
    assert b.poke_pair(post_id)["did"] == "joined" and lan_taken(a) == ["answered"]
    code = a.poke_pair(post_id)["contact"]["pair"]["code"]
    assert lan_taken(b) == ["code"]
    assert a.poke_pair(post_id, code=code, name="kari")["did"] == "said_yes" and lan_taken(b) == ["heard_yes"]
    service = b.transport_service()

    def stopped(pk, content, wait=30, stretch=False, queued=None):
        def stop(mark):
            raise KeyboardInterrupt()

        return type(service).send(service, pk, content, wait=wait, stretch=stretch, queued=stop)

    service.send = stopped
    try:
        with pytest.raises(KeyboardInterrupt):
            b.poke_pair(post_id, code=code, name="ola")
    finally:
        del service.send
    assert lan_taken(a) == ["agreed"] and [p["name"] for p in a.partner_list()] == ["kari"]
    b = reopened(b, ports, 1, 0)
    try:
        b.start(require_inbox=False)
        assert b.poke_pair(post_id)["did"] == "sent_again"
        assert lan_taken(a) == ["over"], "the yes that went again is a step of a pairing that is over"
        assert [p["name"] for p in a.partner_list()] == ["kari"] and [p["name"] for p in b.partner_list()] == ["ola"]
    finally:
        b.close()


def test_an_answer_from_a_key_that_is_a_partner_already_opens_the_contact_of_its_poke(meet):
    """Two that are partners already, bound to aamio-lan, meet over a poke on the local network once more. The answer
    comes over the transport bound to the partner, and is looked at for the contact as an answer over the service is. It
    came as any message from that partner, the contact of the poke waited, and poke pair said it had not been answered
    (the field test of 13 December 2026)."""
    a, b, ports, post_id = met_on_lan(meet)
    assert a.poke_pair(post_id)["did"] == "asked" and lan_taken(b) == ["asked"]
    paired_on(a, b, post_id)
    card = b.scope_card("hall", via=["lan"])
    heard, sent = hear_while(b, lambda: a.poke_send(card=card["card"], proof=card["proof"], over="lan", text="Igjen"))
    again = sent["post"]["id"]
    assert [one["id"] for one in heard["pokes"]] == [again]
    assert b.poke_answer(again, "Ja igjen")["outcome"] == "delivered"
    assert [message["body"]["text"] for message in a.read(wait=10)] == ["Ja igjen"]
    held = [(one["role"], one["state"]) for one in a.contact_list() if one["id"] == again]
    assert held == [("knocker", "open")], "the answer from a partner opens the contact of the poke it answers"
    assert any(one.get("what", "").startswith("Poke %s was answered" % again) for one in a.attention_taken())


def test_two_identical_knocks_at_once_keep_the_way_back_of_the_one_that_went(meet, monkeypatch):
    """Two calls at once with the same card and words in the same second make the same knock, with the same id. The one
    that failed with nothing sent must not take out the contact the other holds for the answer its knock brings (a review
    of 13 December 2026)."""
    a, b, ports = meet
    card = door_card(b, ports)
    went, calls, results = threading.Event(), [], {}

    def knock_call(name, arguments):
        first = not calls
        calls.append(name)
        if first:
            # The first stops before its datagram goes, until the second has sent, or as long as a turn keeps the second
            # from starting, and then nothing went.
            went.wait(3)
            failed = CodedRuntimeError("not_sent", "no datagram left this machine (test)")
            failed.nothing_went = True
            raise failed
        went.set()
        return {"status": "sent", "to": "127.0.0.1:%d" % ports[2], "datagrams": 3}

    def send(which):
        try:
            results[which] = a.poke_send(card=card["card"], proof=card["proof"], over="lan", text="Hei")
        except CodedRuntimeError as error:
            results[which] = error.error_code

    monkeypatch.setattr(a, "_discovery_call", knock_call)
    with mock.patch.object(time, "time", return_value=float(int(time.time()))):
        threads = [threading.Thread(target=send, args=(which,)) for which in ("one", "two")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
    sent = [one for one in results.values() if isinstance(one, dict)]
    assert sorted(str(type(one).__name__) for one in results.values()) == ["dict", "str"] and len(sent) == 1 and len(calls) == 2, results
    held = [(one["role"], one["state"]) for one in a.contact_list() if one["id"] == sent[0]["post"]["id"]]
    assert held == [("knocker", "waiting")], "the knock that went keeps its way back"


def heard_waiting(a, b, ports, card, wall, steady, boot, monkeypatch):
    """b hears one poke from a on the local network, with the clocks in the test's hands, and keeps it."""
    monkeypatch.setattr(b.client, "board", NOWHERE)  # poke_list asks the board for the pokes of a door too
    b.__dict__["contact_clock"] = lambda: (wall[0], steady[0], boot[0])
    text = knock.make(a.keys, card["card"], "lan:127.0.0.1:%d" % ports[0], "Hei", "Venter", int(wall[0]), 600).decode("utf-8")
    monkeypatch.setattr(b, "_discovery_call", lambda name, arguments: {"status": "heard", "cards": [], "bound": ["127.0.0.1:%d" % ports[2]], "seconds": 1,
                                                                       "knocks": [{"knock": text, "heard_from": ["127.0.0.1:1"], "heard_after_ms": 0}]})
    (poke,) = b.poke_hear("127.0.0.1")["pokes"]
    return poke


@pytest.mark.parametrize("set_by", [95400, -3600], ids=["set_forward", "set_back"])
def test_a_poke_heard_while_the_clock_is_not_trusted_lives_its_time_on_the_steady_clock(meet, monkeypatch, set_by):
    """Step 4d, A: a poke heard on the local network on a machine whose clock is not trusted is kept with where the steady
    clock stood when it came and the name of this start of the machine, and lives its time on that clock. The calendar clock
    set while it waits neither ends it nor brings it back, and an answer counts the contact's time from when it came (13
    December 2026)."""
    a, b, ports = meet
    card = door_card(b, ports)
    b.poke_clock("untrusted")
    wall, steady, boot = [float(int(time.time()))], [5000.0], ["boot-one"]
    with mock.patch.object(time, "time", lambda: wall[0]):
        poke = heard_waiting(a, b, ports, card, wall, steady, boot, monkeypatch)
        record = b.pokes.record(poke["id"])
        assert (record["steady"], record["boot"]) == (5000.0, "boot-one")
        steady[0] += 100
        wall[0] += 100 + set_by
        (listed,) = b.poke_list()["pokes"]
        assert (listed["id"], listed["expire_at"]) == (poke["id"], int(wall[0]) + 500), "the clock set: 500 seconds left on the steady clock"
        # The contact in the view ends where the poke does. It kept the end by the clock as it stood when the poke came,
        # and a field test with the clock set 26 hours forward showed it a day in the past (13 December 2026).
        assert listed["contact"]["expires_at"] == listed["expire_at"]
        assert b.poke_show(poke["id"])["contact"]["expires_at"] == int(wall[0]) + 500
        held = []

        def hold(post_id, role, then, since=None, **who):
            held.append(who.get("ttl"))
            raise Stopped()

        monkeypatch.setattr(b, "_contact_hold", hold)
        with pytest.raises(Stopped):
            b.poke_answer(poke["id"], "Ja")
        assert held == [3500], "the contact's time counts from when the poke came, on the steady clock"
        steady[0] += 500
        wall[0] -= 7200
        assert b.poke_list()["pokes"] == [], "its time on the steady clock is over, whatever the calendar clock says"
        with pytest.raises(CodedLookupError):
            b.poke_show(poke["id"])


def test_a_poke_heard_while_the_clock_is_not_trusted_ends_with_a_new_start_of_the_machine(meet, monkeypatch):
    """A new start of the machine ends a poke kept on the steady clock, as it ends a contact: how long the machine was off
    cannot be told by a clock that is not trusted. One heard while the clock is trusted is kept by the calendar clock, as
    before (13 December 2026)."""
    a, b, ports = meet
    card = door_card(b, ports)
    b.poke_clock("untrusted")
    wall, steady, boot = [float(int(time.time()))], [5000.0], ["boot-one"]
    with mock.patch.object(time, "time", lambda: wall[0]):
        poke = heard_waiting(a, b, ports, card, wall, steady, boot, monkeypatch)
        boot[0], steady[0] = "boot-two", 150.0
        wall[0] += 60
        assert b.poke_list()["pokes"] == [] and b.pokes.record(poke["id"]) is None, "a new start of the machine ends it"
    b.poke_clock("trusted")
    del b.__dict__["contact_clock"]
    text = knock.make(a.keys, card["card"], "lan:127.0.0.1:%d" % ports[0], "Hei", "Klokken stemmer", int(time.time()), 600).decode("utf-8")
    monkeypatch.setattr(b, "_discovery_call", lambda name, arguments: {"status": "heard", "cards": [], "bound": ["127.0.0.1:%d" % ports[2]], "seconds": 1,
                                                                       "knocks": [{"knock": text, "heard_from": ["127.0.0.1:1"]}]})
    (trusted,) = b.poke_hear("127.0.0.1")["pokes"]
    assert "steady" not in b.pokes.record(trusted["id"]), "kept by the calendar clock while it is trusted"


def test_pokes_from_two_listenings_keep_their_order_when_the_calendar_goes_back(meet, monkeypatch):
    a, b, ports = meet
    card = door_card(b, ports)
    b.poke_clock("untrusted")
    wall, steady, boot = [float(int(time.time()))], [5000.0], ["boot-one"]
    with mock.patch.object(time, "time", lambda: wall[0]):
        first = heard_waiting(a, b, ports, card, wall, steady, boot, monkeypatch)
        wall[0] -= 600
        steady[0] += 5
        second = heard_waiting(a, b, ports, card, wall, steady, boot, monkeypatch)
        order = [first["id"], second["id"]]
        assert [p["id"] for p in b.pokes.live()] == order
        assert [p["id"] for p in b.pokes.taken()] == order
        assert b.pokes.taken() == []


def test_a_knock_that_expires_during_the_save_does_not_stop_the_next_one(meet, monkeypatch):
    a, b, ports = meet
    now = int(time.time())
    steady = [5000.0]
    b.__dict__["contact_clock"] = lambda: (now, steady[0], "boot-one")
    card = door_card(b, ports)
    reach = "lan:127.0.0.1:%d" % ports[0]

    def knock_at(text, ttl):
        read = knock.read(knock.make(a.keys, card["card"], reach, "Hei", text, now, ttl))
        return dict(read, came=now, steady=steady[0], boot="boot-one")

    first, second = knock_at("First", 60), knock_at("Second", 600)
    saved = b.pokes._save
    def delayed(state, when):
        steady[0] = 5060.0
        saved(state, when)

    monkeypatch.setattr(b.pokes, "_save", delayed)
    seen = []
    assert not b.pokes.take_knock(first, "hall", reach, now, seen.append)
    assert b.pokes.take_knock(second, "hall", reach, now, seen.append)
    assert [p["id"] for p in seen] == [second["id"]]
    assert [p["id"] for p in b.pokes.taken()] == [second["id"]]
    assert b.pokes.taken() == []

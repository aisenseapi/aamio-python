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

import pytest

from loopback_ports import free_udp_ports

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
LAN = ROOT / "addons" / "lan" / "src"
DISCOVERY = ROOT / "addons" / "discovery" / "src"
sys.path.insert(0, str(SRC))

from aamio import addon_process, addons, cli, knock  # noqa: E402
from aamio.crypto import Keys, unb64url  # noqa: E402
from aamio.errors import CodedRuntimeError, CodedValueError  # noqa: E402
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


def test_on_the_command_line(meet, tmp_path, capsys):
    a, b, ports = meet

    def command(*words):
        code = cli.main(["--home", str(tmp_path / "c"), "--host", NOWHERE, "--no-archive"] + list(words))
        return code, json.loads(capsys.readouterr().out)

    code, said = command("poke", "hear", "--bind", "127.0.0.1", "--seconds", "1")
    assert code == 0 and (said["heard"], said["pokes"], said["refused"]) == (0, [], {}) and "No new poke" in said["note"]
    code, said = command("poke", "send", "--to", b.keys.hash[:8], "--over", "lan")
    assert code == 1 and said["error_code"] == "invalid_poke"

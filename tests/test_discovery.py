"""The discovery add-on: a signed card over the local network, sent in one datagram and heard for a while.

The process is called as the core calls it, with the network and the clock in the test's hands, and once with real
sockets on this machine's loopback. Nothing here leaves the machine.
"""

import json
import os
import socket
import sys
import threading
import time
from types import SimpleNamespace

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))
sys.path.insert(0, os.path.join(HERE, "..", "addons", "discovery", "src"))

from aamio import addon_process, addons, cards as core_cards, cli, mcp_server  # noqa: E402
from aamio.crypto import Keys  # noqa: E402
from aamio_discovery import __version__ as ADDON_VERSION, card, datagrams, process  # noqa: E402
from loopback_ports import free_udp_port  # noqa: E402

SOURCE = os.pathsep.join([os.path.join(HERE, "..", "src"), os.path.join(HERE, "..", "addons", "discovery", "src")])
with open(os.path.join(HERE, "card_vectors.json"), encoding="utf-8") as handle:
    PROOFS = json.load(handle)["proof"]
SIGNED = next(case for case in PROOFS["cases"] if case["id"] == "valid")
WRONG = next(case for case in PROOFS["cases"] if case["id"] == "wrong_signer")["proof"]
NOW = SIGNED["now"]
KNOCKS = {"version": "0.7.10", "runtime": "python", "contact": 1}


def request(kind, call, core=None, **arguments):
    return {"aamio_addon": 2, "kind": kind, "name": call, "arguments": arguments, "subject": None, "own_key": None, "state_dir": None,
            "deadline_seconds": 90, "aamio": core or {"version": "0.7.10", "runtime": "python"}}


class Network:
    """The network as the process sees it: what was sent, and what a listening hears."""

    def __init__(self, heard=(), error=None, after_ms=None):
        self.sent = []
        self.listened = []
        self.heard = list(heard)
        self.error = error
        self.after_ms = after_ms

    def send(self, data, host, port, source=None, broadcast=False, repeat=1, interval=1.0):
        if self.error:
            raise self.error
        self.sent.append({"data": data, "host": host, "port": port, "source": source, "broadcast": broadcast, "repeat": repeat, "interval": interval})
        return repeat

    def listen(self, bind, port, seconds, network=None):
        if self.error:
            raise self.error
        self.listened.append((bind, port, seconds, str(network) if network is not None else None))
        got = {"bound": ["%s:%d" % (bind, port)], "heard": list(self.heard), "received": len(self.heard), "ignored": 0, "reasons": {}}
        if self.after_ms is not None:
            got["after_ms"] = list(self.after_ms)
        return got


def run(asked, network=None, now=NOW):
    network = network or Network()
    return process.handle(asked, send=network.send, receive=network.listen, clock=lambda: now)


def card_datagram(text=SIGNED["card"], proof=SIGNED["proof"]):
    return datagrams.card_datagram(text, proof)


# ----------------------------------------------------------------- the process

def test_a_probe_names_the_add_on_and_a_request_on_another_contract_is_refused():
    said = run({"aamio_addon": 2, "kind": "probe"})
    assert said == {"result": {"ok": True, "name": "discovery", "version": ADDON_VERSION, "aamio_addon": 2}, "exit_code": 0, "is_error": False}
    said = run({"aamio_addon": 1, "kind": "command", "name": "listen"})
    assert said["exit_code"] == 2 and said["result"]["reason"] == "not_contract_2"
    said = run(request("command", "scan"))
    assert said["exit_code"] == 2 and said["result"]["reason"] == "unknown_call"


@pytest.mark.parametrize("kind, call", [("command", "announce"), ("tool", "aamio_addon_discovery_announce")])
def test_a_signed_card_goes_in_one_datagram_to_one_machine(kind, call):
    network = Network()
    said = run(request(kind, call, card=SIGNED["card"], proof=SIGNED["proof"], to="192.168.1.31", source="192.168.1.20", port="47500", repeat=3, interval="2"), network)
    assert said["exit_code"] == 0 and said["is_error"] is False
    result = said["result"]
    assert (result["status"], result["to"], result["datagrams"], result["bytes"]) == ("sent", "192.168.1.31:47500", 3, len(card_datagram()))
    assert result["card"] == card.read(SIGNED["card"]) and "without a receipt" in result["note"]
    assert network.sent == [{"data": b"AC1\n" + SIGNED["card"].encode() + b"\n" + SIGNED["proof"].encode(), "host": "192.168.1.31", "port": 47500,
                             "source": "192.168.1.20", "broadcast": False, "repeat": 3, "interval": 2}]


@pytest.mark.parametrize("cidr, broadcast", [("192.168.1.20/24", "192.168.1.255"), ("192.168.1.20/25", "192.168.1.127"), ("192.168.0.200/23", "192.168.1.255"),
                                              ("10.1.2.3/8", "10.255.255.255"), ("172.16.5.9/30", "172.16.5.11")])
def test_a_broadcast_goes_to_the_broadcast_address_the_prefix_gives_and_never_one_guessed(cidr, broadcast):
    network = Network()
    said = run(request("command", "announce", card=SIGNED["card"], proof=SIGNED["proof"], broadcast=cidr), network)
    assert said["exit_code"] == 0 and said["result"]["to"] == broadcast + ":47475"
    assert (network.sent[0]["host"], network.sent[0]["source"], network.sent[0]["broadcast"]) == (broadcast, cidr.split("/")[0], True)


@pytest.mark.parametrize("arguments, reason", [
    ({}, "invalid_target"),
    ({"to": "192.168.1.31", "broadcast": "192.168.1.20/24"}, "invalid_target"),
    ({"broadcast": "192.168.1.20/24", "source": "192.168.1.20"}, "invalid_source"),
    ({"to": "8.8.8.8"}, "invalid_to"),
    ({"to": "0.0.0.0"}, "invalid_to"),
    ({"to": "224.0.0.1"}, "invalid_to"),
    ({"to": "printer.local"}, "invalid_to"),
    ({"to": "100.64.0.1"}, "invalid_to"),
    ({"to": "192.168.1.31", "source": "8.8.4.4"}, "invalid_source"),
    ({"broadcast": "192.168.1.20"}, "invalid_broadcast"),
    ({"broadcast": "192.168.1.20/255.255.255.0"}, "invalid_broadcast"),
    ({"broadcast": "192.168.01.20/24"}, "invalid_broadcast"),
    ({"to": "192.168.01.31"}, "invalid_to"),
    ({"broadcast": "192.168.1.20/31"}, "invalid_broadcast"),
    ({"broadcast": "192.168.1.255/24"}, "invalid_broadcast"),
    ({"broadcast": "192.168.1.0/24"}, "invalid_broadcast"),
    ({"broadcast": "127.0.0.1/8"}, "invalid_broadcast"),
    ({"broadcast": "8.8.8.8/24"}, "invalid_broadcast"),
    ({"to": "192.168.1.31", "port": "0"}, "invalid_port"),
    ({"to": "192.168.1.31", "port": 65536}, "invalid_port"),
    ({"to": "192.168.1.31", "repeat": 11}, "invalid_repeat"),
    ({"to": "192.168.1.31", "interval": "31"}, "invalid_interval"),
])
def test_an_address_a_port_or_a_count_that_cannot_be_used_sends_nothing(arguments, reason):
    network = Network()
    said = run(request("command", "announce", card=SIGNED["card"], proof=SIGNED["proof"], **arguments), network)
    assert said["exit_code"] == 2 and said["is_error"] is True and said["result"]["reason"] == reason, said
    assert said["result"]["fix"].endswith("Nothing was sent.") and network.sent == []


@pytest.mark.parametrize("arguments, now, reason", [
    ({"card": "aamio:scope/k7rq2m4xw5tbz3yd6ena", "proof": SIGNED["proof"]}, NOW, "card_invalid_proof"),
    ({"card": SIGNED["card"]}, NOW, "card_unverified"),
    ({"card": SIGNED["card"], "proof": WRONG}, NOW, "card_invalid_proof"),
    ({"card": SIGNED["card"], "proof": SIGNED["proof"]}, 2000000000, "card_expired"),
    ({"card": "not a card", "proof": SIGNED["proof"]}, NOW, "invalid_card"),
    ({"card": 7, "proof": SIGNED["proof"]}, NOW, "invalid_card"),
])
def test_only_a_signed_card_that_is_good_is_announced(arguments, now, reason):
    network = Network()
    said = run(request("command", "announce", to="192.168.1.31", **arguments), network, now=now)
    assert said["exit_code"] == 2 and said["result"]["reason"] == reason and network.sent == []


def test_a_datagram_the_system_would_not_send_is_said_as_unreachable():
    said = run(request("command", "announce", card=SIGNED["card"], proof=SIGNED["proof"], to="192.168.1.31"), Network(error=OSError(101, "Network is unreachable")))
    assert said["exit_code"] == 5 and said["result"]["reason"] == "not_sent" and "Network is unreachable" in said["result"]["fix"]


def test_cards_heard_come_back_once_each_with_what_their_proof_says():
    other = "aamio:scope/m2n3p4q5r6s7t2u3v4w5?t=1900000000"
    heard = [("192.168.1.31:51000", card_datagram()), ("192.168.1.31:51000", card_datagram()), ("192.168.1.40:52000", card_datagram()),
             ("192.168.1.41:53000", card_datagram(proof=WRONG)), ("192.168.1.42:54000", b"AC1\n" + other.encode() + b"\n" + SIGNED["proof"].encode()),
             ("192.168.1.43:55000", b"hello"), ("192.168.1.44:56000", b"AC1\nnot a card\n" + SIGNED["proof"].encode()),
             ("192.168.1.45:57000", b"AC1\n" + SIGNED["card"].encode()), ("192.168.1.46:58000", b"AC1\n\xff\xfe\n")]
    network = Network(heard)
    said = run(request("command", "listen", core=KNOCKS, bind="192.168.1.20", broadcast="192.168.1.20/24", seconds="20"), network)
    assert network.listened == [("192.168.1.20", 47475, 20, "192.168.1.0/24")]
    result = said["result"]
    assert said["exit_code"] == 0 and result["status"] == "heard" and result["bound"] == ["192.168.1.20:47475"] and result["seconds"] == 20
    verified, wrong, unsigned = result["cards"]
    assert (verified["signature"], verified["heard_from"], verified["signed_by"], verified["signed"]) == (
        "verified", ["192.168.1.31:51000", "192.168.1.40:52000"], card.read(SIGNED["card"])["key"], {"card": SIGNED["card"], "proof": SIGNED["proof"]})
    assert verified["card"] == card.read(SIGNED["card"]) and "untrusted input" in verified["note"] and "says nothing of whose key it is" in verified["note"]
    assert verified["knock"] == 'aamio poke send --card "%s" --proof %s knocks on whoever made the card: they see your poke and may answer once, sealed to your key.' % (SIGNED["card"], SIGNED["proof"])
    assert (wrong["signature"], wrong["heard_from"], "signed" in wrong, "knock" in wrong) == ("invalid_proof", ["192.168.1.41:53000"], False, False)
    assert (unsigned["signature"], unsigned["card"]["address"], "knock" in unsigned) == ("invalid_proof", "m2n3p4q5r6s7t2u3v4w5", False)
    assert result["received_datagrams"] == 9 and result["ignored_datagrams"] == 4 and result["ignored_reasons"] == {"not_a_card": 3, "not_understood": 1}


def test_a_card_is_told_how_to_knock_only_to_a_core_that_knocks_and_in_its_own_words_over_mcp():
    network = Network([("192.168.1.31:51000", card_datagram())])
    said = run(request("command", "listen", bind="192.168.1.20"), network)
    assert "knock" not in said["result"]["cards"][0]
    said = run(request("tool", "aamio_addon_discovery_listen", core=KNOCKS, bind="192.168.1.20"), network)
    assert said["result"]["cards"][0]["knock"].startswith("aamio_poke_send with the card and the proof in signed")


def test_a_card_that_ended_is_passed_over_two_minutes_after_its_time():
    network = Network([("192.168.1.31:51000", card_datagram())])
    expires = card.read(SIGNED["card"])["expires_at"]
    assert run(request("command", "listen", bind="192.168.1.20"), network, now=expires + 120)["result"]["status"] == "heard"
    said = run(request("command", "listen", bind="192.168.1.20"), network, now=expires + 121)
    assert said["exit_code"] == 3 and said["result"]["status"] == "nothing_heard" and said["result"]["ignored_reasons"] == {"card_expired": 1}
    assert "No card was heard in 10 seconds" in said["result"]["note"]


@pytest.mark.parametrize("arguments, reason", [
    ({}, "invalid_bind"),
    ({"bind": "0.0.0.0"}, "invalid_bind"),
    ({"bind": "8.8.8.8"}, "invalid_bind"),
    ({"bind": "192.168.1.20", "broadcast": "192.168.1.21/24"}, "invalid_broadcast"),
    ({"bind": "192.168.1.20", "seconds": 61}, "invalid_seconds"),
    ({"bind": "192.168.1.20", "seconds": "0"}, "invalid_seconds"),
    ({"bind": "192.168.1.20", "port": "x"}, "invalid_port"),
])
def test_a_listening_on_an_address_that_cannot_be_used_hears_nothing(arguments, reason):
    network = Network()
    said = run(request("command", "listen", **arguments), network)
    assert said["exit_code"] == 2 and said["result"]["reason"] == reason and network.listened == []


def test_a_port_that_cannot_be_listened_on_is_said_as_unreachable():
    said = run(request("command", "listen", bind="192.168.1.20"), Network(error=OSError(98, "Address already in use")))
    assert said["exit_code"] == 5 and said["result"]["reason"] == "cannot_listen" and "another program holds the port" in said["result"]["fix"]


# ----------------------------------------------------------------- a poke for the local network

KNOCK = 'AK1\n{"v":1}\n' + "s" * 86


def test_a_knock_the_core_made_goes_as_it_is_to_one_machine_and_only_on_the_command_line():
    network = Network()
    said = run(request("command", "knock", knock=KNOCK, to="192.168.1.31", repeat="3"), network)
    assert said["exit_code"] == 0 and said["result"]["status"] == "sent" and said["result"]["to"] == "192.168.1.31:47475" and said["result"]["datagrams"] == 3
    assert "aamio poke hear" in said["result"]["note"]
    assert network.sent == [{"data": KNOCK.encode(), "host": "192.168.1.31", "port": 47475, "source": None, "broadcast": False, "repeat": 3, "interval": 1}]
    for arguments, reason in (({"knock": "AC1\nnot a knock", "to": "192.168.1.31"}, "invalid_knock"), ({"knock": KNOCK + "x" * 2048, "to": "192.168.1.31"}, "invalid_knock"),
                              ({"knock": KNOCK}, "invalid_to"), ({"knock": KNOCK, "to": "8.8.8.8"}, "invalid_to"), ({"knock": KNOCK, "to": "192.168.1.31", "port": "0"}, "invalid_port")):
        network = Network()
        said = run(request("command", "knock", **arguments), network)
        assert said["exit_code"] == 2 and said["result"]["reason"] == reason and network.sent == [], arguments
    assert run(request("tool", "aamio_addon_discovery_knock", knock=KNOCK, to="192.168.1.31"))["result"]["reason"] == "unknown_call", "no model sends a knock"


def test_knocks_heard_come_back_as_text_for_the_core_and_count_as_heard():
    heard = [("192.168.1.31:51000", KNOCK.encode()), ("192.168.1.31:51000", KNOCK.encode()), ("192.168.1.40:52000", KNOCK.encode()),
             ("192.168.1.41:53000", b"AK1\n" + b"\xff" * 10), ("192.168.1.42:54000", b"AK1\n" + b"x" * 2048)]
    said = run(request("command", "listen", bind="192.168.1.20"), Network(heard))
    result = said["result"]
    assert said["exit_code"] == 0 and result["status"] == "heard" and result["cards"] == []
    assert result["knocks"] == [{"knock": KNOCK, "heard_from": ["192.168.1.31:51000", "192.168.1.40:52000"]}] and "aamio poke hear" in result["knocks_note"]
    assert result["ignored_reasons"] == {"not_a_card": 2}, "a knock that is no text or too large is passed over"
    plain = run(request("command", "listen", bind="192.168.1.20"), Network([("192.168.1.31:51000", card_datagram())]))["result"]
    assert "knocks" not in plain and "knocks_note" not in plain


def test_the_add_on_says_when_each_poke_was_first_heard_counted_from_the_start_of_the_listening():
    """A core whose clock is not trusted counts a poke's time from when it came, so the add-on says it: the milliseconds
    from the start of the listening to the first time each poke was heard. A receiver that gives no times gives none, and
    neither does one whose times do not fit what it heard (a review of 13 December 2026)."""
    heard = [("192.168.1.31:51000", KNOCK.encode()), ("192.168.1.40:52000", KNOCK.encode()), ("192.168.1.31:51000", card_datagram())]
    timed = run(request("command", "listen", bind="192.168.1.20"), Network(heard, after_ms=[1250, 4000, 4100]))["result"]
    assert timed["knocks"] == [{"knock": KNOCK, "heard_from": ["192.168.1.31:51000", "192.168.1.40:52000"], "heard_after_ms": 1250}]
    for times in (None, [1250, 4000], [-1, 4000, 4100], ["1250", 4000, 4100], [True, 4000, 4100]):
        untimed = run(request("command", "listen", bind="192.168.1.20"), Network(heard, after_ms=times))["result"]
        assert untimed["knocks"] == [{"knock": KNOCK, "heard_from": ["192.168.1.31:51000", "192.168.1.40:52000"]}], times


# ----------------------------------------------------------------- real sockets on the loopback

def listening_on(port, seconds, **arguments):
    """A listening through the process in a thread of its own: (the thread, the answer when it is done, bound), where
    bound is set once its socket is bound."""
    bound, said = threading.Event(), {}

    def receive(bind, number, length, network=None):
        return datagrams.listen(bind, number, length, network, ready=bound.set)

    asked = request("command", "listen", bind="127.0.0.1", port=str(port), seconds=str(seconds), **arguments)
    thread = threading.Thread(target=lambda: said.update(process.handle(asked, receive=receive, clock=lambda: NOW)))
    thread.start()
    assert bound.wait(10), "the listening bound its socket"
    return thread, said


def test_a_card_announced_on_the_loopback_is_heard_and_a_second_listener_cannot_share_the_port():
    port = free_udp_port()
    thread, heard = listening_on(port, 2, core=KNOCKS)
    try:
        second = process.handle(request("command", "listen", bind="127.0.0.1", port=str(port), seconds="1"), clock=lambda: NOW)
        sent = process.handle(request("command", "announce", card=SIGNED["card"], proof=SIGNED["proof"], to="127.0.0.1", port=str(port), repeat=2), clock=lambda: NOW)
    finally:
        thread.join(10)
    assert second["exit_code"] == 5 and second["result"]["reason"] == "cannot_listen", "the port is held by one listener alone"
    assert sent["exit_code"] == 0 and sent["result"]["datagrams"] == 2
    result = heard["result"]
    assert heard["exit_code"] == 0 and result["bound"] == ["127.0.0.1:%d" % port] and len(result["cards"]) == 1 and result["received_datagrams"] == 2
    assert result["cards"][0]["signature"] == "verified" and result["cards"][0]["heard_from"][0].startswith("127.0.0.1:") and "knock" in result["cards"][0]


def test_a_listening_says_when_each_datagram_came():
    """The milliseconds from the start of the listening to each datagram it keeps, in the order they came."""
    port = free_udp_port()
    bound, got = threading.Event(), {}
    thread = threading.Thread(target=lambda: got.update(datagrams.listen("127.0.0.1", port, 2, ready=bound.set)))
    thread.start()
    try:
        assert bound.wait(10)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.sendto(KNOCK.encode(), ("127.0.0.1", port))
            time.sleep(0.3)
            sock.sendto(KNOCK.encode(), ("127.0.0.1", port))
    finally:
        thread.join(10)
    after = got["after_ms"]
    assert len(got["heard"]) == len(after) == 2 and all(type(one) is int and 0 <= one <= 2500 for one in after) and after[1] >= after[0] + 200, after


def test_a_datagram_larger_than_the_most_is_counted_and_passed_over():
    port = free_udp_port()
    bound, got = threading.Event(), {}
    thread = threading.Thread(target=lambda: got.update(datagrams.listen("127.0.0.1", port, 1, ready=bound.set)))
    thread.start()
    try:
        assert bound.wait(10)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.sendto(b"x" * (datagrams.MAX_DATAGRAM + 1), ("127.0.0.1", port))
            sock.sendto(card_datagram(), ("127.0.0.1", port))
            sender = "127.0.0.1:%d" % sock.getsockname()[1]
    finally:
        thread.join(10)
    assert got["received"] == 2 and got["reasons"] == {"too_large": 1} and got["heard"] == [(sender, card_datagram())]


def test_a_card_heard_after_its_end_is_shown_without_a_way_to_knock_on_it():
    """Heard within the two minutes a clock may be behind, a card that has ended is shown, and the poke the core would
    turn down is not offered (a review of 12 December 2026)."""
    network = Network([("192.168.1.31:51000", card_datagram())])
    expires = card.read(SIGNED["card"])["expires_at"]
    before = run(request("command", "listen", core=KNOCKS, bind="192.168.1.20"), network, now=expires - 1)["result"]["cards"][0]
    assert "knock" in before and "It is good until" in before["note"] and "ended" not in before["note"]
    for now in (expires, expires + 1, expires + 120):
        heard = run(request("command", "listen", core=KNOCKS, bind="192.168.1.20"), network, now=now)["result"]["cards"][0]
        assert heard["signature"] == "verified" and "knock" not in heard and "It has ended" in heard["note"] and "good until" not in heard["note"], now


def test_a_card_heard_by_a_machine_whose_clock_is_not_trusted_is_shown_and_offered_whatever_its_end_where_it_names_a_place_there():
    """A core whose owner does not trust its clock says so. The end of a card with a place on the local network is left to
    the machine that made it, which checks a poke sent with it there (step 4d of first contact). One with no place there
    goes through the board, where the core judges its end by this clock, so once it has ended by it, it is shown with no way
    to knock and what to do instead (a review of 13 December 2026)."""
    keys = Keys(bytes(range(64, 96)))
    placed_text = core_cards.text("k7rq2m4xw5tbz3yd6ena", keys.public, NOW + 600, "field", ["lan:192.168.1.31:47476"])
    placed = Network([("192.168.1.31:51000", card_datagram(placed_text, core_cards.proof(keys, placed_text)))])
    plain = Network([("192.168.1.31:51000", card_datagram())])
    untrusted = dict(KNOCKS, clock="untrusted")
    for now in (NOW + 599, NOW + 600, NOW + 721, NOW + 10 ** 6):
        (heard,) = run(request("command", "listen", core=untrusted, bind="192.168.1.20"), placed, now=now)["result"]["cards"]
        assert "--over lan" in heard["knock"] and "not trusted" in heard["note"] and "good until" not in heard["note"] and "It has ended" not in heard["note"], now
    expires = card.read(SIGNED["card"])["expires_at"]
    (before,) = run(request("command", "listen", core=untrusted, bind="192.168.1.20"), plain, now=expires - 1)["result"]["cards"]
    assert before["knock"].startswith("aamio poke send") and "--over lan" not in before["knock"] and "good until" in before["note"]
    for now in (expires, expires + 121, expires + 10 ** 6):
        for kind, call in (("command", "listen"), ("tool", "aamio_addon_discovery_listen")):
            (heard,) = run(request(kind, call, core=untrusted, bind="192.168.1.20"), plain, now=now)["result"]["cards"]
            assert "knock" not in heard and "ended by this machine's clock, which is not trusted" in heard["note"] and "set the clock" in heard["note"], (now, kind)
    passed = run(request("command", "listen", core=KNOCKS, bind="192.168.1.20"), plain, now=expires + 121)["result"]
    assert passed["cards"] == [] and passed["ignored_reasons"] == {"card_expired": 1}, "a clock that is trusted passes over a card long ended"


def test_on_a_machine_whose_clock_is_not_trusted_the_advice_knocks_over_the_local_network_where_the_card_names_a_place():
    """Through the board the end of a card is judged by this clock, so the advice for a card shown whatever its end goes over
    the local network, where the machine that made the card judges it, on the command line also when the card was heard
    over MCP (a review of 13 December 2026)."""
    keys = Keys(bytes(range(64, 96)))
    text = core_cards.text("k7rq2m4xw5tbz3yd6ena", keys.public, NOW + 600, "field", ["lan:192.168.1.31:47476"])
    proof = core_cards.proof(keys, text)
    network = Network([("192.168.1.31:51000", card_datagram(text, proof))])
    untrusted = dict(KNOCKS, clock="untrusted")
    (heard,) = run(request("command", "listen", core=untrusted, bind="192.168.1.20"), network, now=NOW + 10 ** 6)["result"]["cards"]
    assert heard["knock"].startswith('aamio poke send --card "%s" --proof %s --over lan knocks on whoever made the card, on the local network' % (text, proof)), heard
    (trusted,) = run(request("command", "listen", core=KNOCKS, bind="192.168.1.20"), network, now=NOW)["result"]["cards"]
    assert trusted["knock"].startswith('aamio poke send --card "%s" --proof %s knocks' % (text, proof)), "a clock that is trusted keeps the advice it had"
    (tool,) = run(request("tool", "aamio_addon_discovery_listen", core=untrusted, bind="192.168.1.20"), network, now=NOW + 10 ** 6)["result"]["cards"]
    assert tool["knock"] == "A poke on the local network goes from the command line only: " + heard["knock"], "over MCP the board would judge the card here"
    (board,) = run(request("tool", "aamio_addon_discovery_listen", core=KNOCKS, bind="192.168.1.20"), network, now=NOW)["result"]["cards"]
    assert board["knock"].startswith("aamio_poke_send"), "a clock that is trusted keeps the board's advice over MCP"
    (plain,) = run(request("command", "listen", core=untrusted, bind="192.168.1.20"), Network([("192.168.1.31:51000", card_datagram())]), now=NOW)["result"]["cards"]
    assert "--over lan" not in plain["knock"], "a card that names no place on the local network keeps the board's advice"


SENDS = [("announce", {"card": SIGNED["card"], "proof": SIGNED["proof"], "to": "192.168.1.31"}), ("knock", {"knock": KNOCK, "to": "192.168.1.31"})]


@pytest.mark.parametrize("call, arguments", SENDS)
def test_a_send_that_stopped_says_whether_anything_went(call, arguments):
    for went, reason in ((0, "not_sent"), (2, "partial_send")):
        said = run(request("command", call, repeat="3", **arguments), Network(error=datagrams.NotAllSent(OSError(101, "Network is unreachable"), went)))
        assert said["exit_code"] == 5 and (said["result"]["reason"], said["result"]["datagrams"]) == (reason, went)
        assert ("may have been heard" in said["result"]["fix"]) is (went > 0)


@pytest.mark.parametrize("call, arguments", SENDS)
def test_datagrams_that_would_outlast_the_call_are_not_begun(call, arguments):
    network = Network()
    assert run(request("command", call, repeat="10", interval="9", **arguments), network)["exit_code"] == 0 and len(network.sent) == 1, "81 seconds fit in 85"
    network = Network()
    said = run(request("command", call, repeat="10", interval="10", **arguments), network)
    assert said["exit_code"] == 2 and said["result"]["reason"] == "too_long" and network.sent == []
    asked = request("command", call, repeat="4", interval="10", **arguments)
    asked["deadline_seconds"] = 30
    network = Network()
    said = run(asked, network)
    assert said["result"]["reason"] == "too_long" and network.sent == [], "the call's own time, when the request gives it"


def test_the_system_turning_a_datagram_down_is_said_with_how_many_went():
    with pytest.raises(datagrams.NotAllSent) as stopped:
        datagrams.send(b"x" * 70000, "127.0.0.1", 9, repeat=2, interval=0, sleep=lambda seconds: None)
    assert stopped.value.sent == 0 and isinstance(stopped.value, OSError)


def test_a_send_the_system_stops_partway_says_how_many_went_before_it(monkeypatch):
    class TakesTwo:
        """A socket the system takes two datagrams from, and then no more."""

        def __init__(self, *given):
            self.went = 0

        def __enter__(self):
            return self

        def __exit__(self, *given):
            return False

        def setsockopt(self, *given):
            pass

        def bind(self, *given):
            pass

        def sendto(self, data, address):
            if self.went == 2:
                raise OSError(101, "Network is unreachable")
            self.went += 1
            return len(data)

    # The add-on's own view of the socket module, and nothing else in this process.
    monkeypatch.setattr(datagrams, "socket", SimpleNamespace(socket=TakesTwo, AF_INET=socket.AF_INET, SOCK_DGRAM=socket.SOCK_DGRAM,
                                                            SOL_SOCKET=socket.SOL_SOCKET, SO_BROADCAST=socket.SO_BROADCAST))
    with pytest.raises(datagrams.NotAllSent) as stopped:
        datagrams.send(b"AK1", "127.0.0.1", 9, repeat=3, interval=0, sleep=lambda seconds: None)
    assert stopped.value.sent == 2, "two went, and may be heard"


# ----------------------------------------------------------------- through the core

@pytest.fixture
def real_addon(monkeypatch):
    """discovery as this tree has it, named by AAMIO_ADDONS, on the path of the processes the core starts."""
    monkeypatch.setenv("AAMIO_ADDONS", "aamio_discovery")
    monkeypatch.setenv("PYTHONPATH", SOURCE + os.pathsep + os.environ.get("PYTHONPATH", ""))
    monkeypatch.setattr(addons, "_cache", {})
    monkeypatch.setattr(addons, "_home", None)
    monkeypatch.setattr(addon_process, "_limits", {})


def command(capsys, home, *words):
    try:
        code = cli.main(["--home", home, "--host", "https://fake.test", "--no-archive"] + list(words))
    except SystemExit as stop:
        code = stop.code
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_the_core_lists_discovery_from_its_manifest_and_offers_its_two_tools(real_addon, tmp_path, capsys):
    code, out, _ = command(capsys, str(tmp_path / "home"), "addon", "list")
    row = json.loads(out)["addons"][0]
    assert code == 0 and row["name"] == "discovery" and row["contract"] == 2 and row["version"] == ADDON_VERSION
    assert sorted(row["commands"]) == ["announce", "knock", "listen"] and row["mcp_tools"] == ["aamio_addon_discovery_announce", "aamio_addon_discovery_listen"]
    assert row.get("environment", []) == [], "it asks for no variable of the user's"
    tools = {tool["name"]: tool for tool in mcp_server.tools()}
    assert tools["aamio_addon_discovery_listen"]["annotations"]["readOnlyHint"] is True and tools["aamio_addon_discovery_announce"]["annotations"]["readOnlyHint"] is False
    assert tools["aamio_addon_discovery_listen"]["inputSchema"]["required"] == ["bind"]


def test_on_the_command_line_a_listening_that_hears_nothing_says_so_with_exit_code_3(real_addon, tmp_path, capsys):
    home = str(tmp_path / "home")
    code, out, _ = command(capsys, home, "addon", "discovery", "listen", "--bind", "127.0.0.1", "--port", str(free_udp_port()), "--seconds", "1")
    said = json.loads(out)
    assert code == 3 and said["status"] == "nothing_heard" and said["cards"] == []
    code, out, _ = command(capsys, home, "addon", "discovery", "announce", SIGNED["card"], SIGNED["proof"], "--to", "8.8.8.8")
    assert code == 2 and json.loads(out)["reason"] == "invalid_to", "a public address is refused before anything is sent"
    assert not os.path.exists(os.path.join(home, "addons", "discovery")), "no command needs the home, so none made a directory in it"

"""What a partner's route takes, for an add-on that sends over a transport, and what an add-on may take of what came.

Service.limits says a route's transport and profile, whether it goes sealed, the most content one message carries
there, and how long a size takes. Service.entries and Service.taken let an add-on take its own messages and leave the
rest to read. The simulated radio from addons/sim-radio runs on 127.0.0.1 with the frame each test gives it.
"""

import os
import pathlib
import sys
import time

import pytest

from loopback_ports import free_udp_ports

ROOT = pathlib.Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
SIM = ROOT / "addons" / "sim-radio" / "src"
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(SIM))

from aamio import addons, carrier, carry, transports
from aamio.errors import CodedLookupError
from aamio.runtime import Runtime

NOWHERE = "http://127.0.0.1:9"
SEALED_OVERHEAD = 147    # the outer part, the inner head, the signature and the box's tag of a sealed envelope
READABLE_OVERHEAD = 97   # the head and the signature of a readable one


@pytest.fixture
def radio_env(tmp_path, monkeypatch):
    """sim-radio named in AAMIO_ADDONS, the transports' folders under tmp_path, and the packages on the path a child process gets."""
    monkeypatch.syspath_prepend(str(SIM))
    monkeypatch.setenv("AAMIO_ADDONS", "aamio_sim_radio")
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(SRC), str(SIM)]))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    for key in list(os.environ):
        if key.startswith("AAMIO_SIM_") or key == "AAMIO_HOST":
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(addons, "_home", None)
    monkeypatch.setattr(addons, "_cache", {})
    return tmp_path


def radio_variables(port, peer, frame=64, rate=4000):
    return {"AAMIO_SIM_PORT": str(port), "AAMIO_SIM_PEERS": str(peer), "AAMIO_SIM_MAX_FRAME": str(frame), "AAMIO_SIM_RATE": str(rate)}


def asking(tmp_path, frame, rate=4000, profile=None, readable=False, max_content=None):
    """A home whose partner b is bound to the radio with that frame, and b's raw key. b does not run."""
    port, peer = free_udp_ports(2)
    other = Runtime(home=str(tmp_path / "b"), host=NOWHERE)
    key = other.keys.public
    other.close()
    a = Runtime(home=str(tmp_path / "a"), host=NOWHERE)
    a.partner_add("b", key)
    if profile:
        transports.profile_add(a, profile, readable=readable, max_content=max_content)
    transports.bind(a, "b", "sim-radio", profile)
    a.transport_service().environ = dict(os.environ, **radio_variables(port, peer, frame, rate))
    return a, transports.unb64url(key)


@pytest.mark.parametrize("frame", [255, 64])
def test_a_route_says_its_transport_frame_and_the_most_a_sealed_message_carries(radio_env, frame):
    a, pk = asking(radio_env, frame)
    try:
        said = a.transport_service().limits(pk)
        assert (said["via"], said["profile"], said["sealed"], said["frame"]) == ("sim-radio", "sealed", True, frame)
        assert said["max_content"] == 255 * (frame - 9) - SEALED_OVERHEAD
    finally:
        a.close()


def test_a_profile_s_own_most_wins_when_it_is_smaller_and_a_readable_one_says_so(radio_env):
    a, pk = asking(radio_env / "small", 255, profile="small", max_content=5000)
    try:
        assert a.transport_service().limits(pk)["max_content"] == 5000
    finally:
        a.close()
    a, pk = asking(radio_env / "open", 64, profile="open", readable=True)
    try:
        said = a.transport_service().limits(pk)
        assert said["sealed"] is False and said["profile"] == "open"
        assert said["max_content"] == 255 * (64 - 9) - READABLE_OVERHEAD
    finally:
        a.close()


def test_the_time_is_the_carrier_s_patience_and_grows_with_the_size(radio_env):
    a, pk = asking(radio_env, 255, rate=4000)
    try:
        small, big = (a.transport_service().limits(pk, size=size)["seconds"] for size in (100, 20000))
        frames = lambda size: -(-size // (255 - carry.FRAME_HEADER))
        expected = carrier.SLACK * (255 / 4000) * (4 * frames(carrier.ANSWER_BYTES) + frames(20000 + carrier.MESSAGE_BYTES))
        assert 0 < small < big and big == pytest.approx(expected)
    finally:
        a.close()


def test_a_partner_without_a_transport_is_refused(radio_env):
    a = Runtime(home=str(radio_env / "a"), host=NOWHERE)
    try:
        other = Runtime(home=str(radio_env / "b"), host=NOWHERE)
        key = other.keys.public
        other.close()
        a.partner_add("b", key)
        with pytest.raises(CodedLookupError) as refused:
            a.transport_service().limits(transports.unb64url(key))
        assert refused.value.error_code == "transport_unbound"
    finally:
        a.close()


@pytest.mark.parametrize("frame", [255, 64, 10])
def test_the_most_is_what_carry_sends_in_one_message_and_a_byte_more_is_not(frame):
    most = carry.MOST_FRAMES * (frame - carry.FRAME_HEADER) - SEALED_OVERHEAD
    assert carry.MOST_FRAMES == 255
    assert len(carry.split(bytes(most + SEALED_OVERHEAD), frame)) == carry.MOST_FRAMES
    with pytest.raises(carry.CarryRefused):
        carry.split(bytes(most + SEALED_OVERHEAD + 1), frame)


def test_an_add_on_takes_its_own_messages_and_read_hands_over_the_rest(radio_env):
    """Guards what must not change: entries() and taken(marks) did this in 0.7.9 too, and this test passes there. They
    are described for add-ons from 0.7.10, and aamio-files 0.4.0 is built on them."""
    port_a, port_b = free_udp_ports(2)
    a = Runtime(home=str(radio_env / "a"), host=NOWHERE)
    b = Runtime(home=str(radio_env / "b"), host=NOWHERE)
    try:
        a.partner_add("b", b.keys.public)
        b.partner_add("a", a.keys.public)
        transports.bind(a, "b", "sim-radio")
        transports.bind(b, "a", "sim-radio")
        a.transport_service().environ = dict(os.environ, **radio_variables(port_a, port_b, 255))
        b.transport_service().environ = dict(os.environ, **radio_variables(port_b, port_a, 255))
        service = b.transport_service()
        service.start()
        for text, data in (("chat", None), ("aamio-files offer", {"files": {"v": 1, "kind": "offer"}})):
            assert a.send("b", text, data)["status"] == "confirmed"
        until = time.monotonic() + 30
        while len(service.entries()) < 2:
            assert time.monotonic() < until, service.entries()
            time.sleep(0.1)
        mine = [entry for entry in service.entries() if (entry["body"].get("data") or {}).get("files")]
        assert len(mine) == 1 and mine[0]["from_key"] == a.keys.public and mine[0]["encrypted"] is True
        service.taken([mine[0]["mark"]])
        assert [entry["body"]["text"] for entry in service.entries()] == ["chat"]
        assert [message["body"]["text"] for message in b.read(wait=0)] == ["chat"], "the add-on's message is not read again"
    finally:
        a.close()
        b.close()

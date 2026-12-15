"""Local in-memory carry round trip with a real signed receipt in each direction."""
import time

from aamio import carry, carry_state
from aamio.crypto import Keys, b64url, unb64url
from .bridge import Bridge, OTHER
from .modem import Modem


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def link_demo():
    parties = {s: carry_state.CarryState(Keys.generate()) for s in ("left", "right")}
    pubs = {name: obj.keys.public_raw for name, obj in parties.items()}
    profile = carry_state.profile()
    now = [time.monotonic()]
    bridge = Bridge(carry.hint(pubs["left"]), carry.hint(pubs["right"]), int(time.time()) + 60,
                    clock=lambda: now[0])
    modems = {s: Modem(bridge, s) for s in parties}

    def hop(side, envelope):
        target = OTHER[side]
        for piece in carry.split(envelope, bridge.links[side].frame_bytes):
            modems[side].feed(b"RX " + b64url(piece).encode("ascii") + b"\n")
        require(bridge.queues[target], "not_queued")
        pieces = []
        while bridge.queues[target]:
            now[0] = max(now[0], bridge.paused_until[target])
            wire = modems[target].outgoing()
            require(wire is not None, "missing_transmission")
            command, token, body = wire.split()
            require(command == b"TXID", "bad_command")
            pieces.append(unb64url(body.decode("ascii")))
            modems[target].feed(b"TXOKID " + token + b"\n")
        unpacked = carry.reassemble(pieces)
        require(envelope == unpacked, "bytes_changed")
        return parties[target].deliver(unpacked, [pubs[side]], profile, time.monotonic(), int(time.time()))

    for side in ("left", "right"):
        remote = OTHER[side]
        here, peer = parties[side], pubs[remote]
        session, ask = here.ask(peer, profile, time.monotonic())
        _, challenge, _ = hop(side, ask)
        _, opening, _ = hop(remote, challenge)
        hop(side, opening)
        data = here.send(peer, session, b"x" * 293, profile)
        require(len(data) == 440, "wrong_size")
        accepted, ack, reading = hop(side, data)
        require(accepted == "accepted" and reading.content == b"x" * 293, "not_accepted")
        hop(remote, ack)
        require(here.outcome(carry_state.mark(peer, session, 1)) == "confirmed", "not_confirmed")
    return {**bridge.status(), "confirmed_by_endpoints": 2}

"""Exercise the CLI and both real endpoints in fresh interpreters, with no network."""
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from aamio import carry, carry_state
from aamio.crypto import Keys


def endpoint(action, name, peer, message, receipt):
    # Only disposable test keys, local files, and one private key per endpoint.
    keys = Keys(Path(name + ".seed").read_bytes())
    partner = Path(peer + ".pub").read_bytes()
    runtime = carry_state.CarryState(keys, str(Path(name + ".json").resolve()))
    profile = carry_state.profile(challenge=False, accept_unchallenged=True)
    now = int(time.time())
    if action == "send":
        session = runtime.one_way(partner, now + 300)
        raw = runtime.send(partner, session, b"relay restart", profile)
        Path(name + ".mark").write_text(carry_state.mark(partner, session, 1), encoding="ascii")
        Path(message).write_bytes(raw)
        return sha256(raw).hexdigest()
    if action in ("receive", "interrupt"):
        state, proof, got = runtime.deliver(Path(message).read_bytes(), [partner], profile, 1, now)
        assert got.content == b"relay restart" and len(runtime.durable["stored"]) == 1
        if action == "interrupt":
            assert state == "accepted" and proof
            os._exit(19)  # durable store committed, return envelope deliberately lost
        Path(receipt).write_bytes(proof)
        return state
    mark = Path(name + ".mark").read_text(encoding="ascii")
    if action == "confirm":
        _, answer, got = runtime.deliver(Path(receipt).read_bytes(), [partner], profile, 2, now)
        assert got.kind == carry.RECEIPT and answer is None
    else:
        assert action == "outcome"
    return runtime.outcome(mark)


if __name__ == "__main__":
    print(json.dumps(endpoint(*sys.argv[1:])))


def test_two_directions_lost_receipt_and_fresh_processes(tmp_path):
    def run(*args, rc=0):
        result = subprocess.run([sys.executable, "-B", *args], cwd=tmp_path, timeout=20,
                                capture_output=True, text=True)
        assert result.returncode == rc, result.stderr
        if rc == 0:
            return json.loads(result.stdout)

    def relay(*args):
        return run("-m", "aamio_relay", "spool", *args)

    for name in ("a", "b"):
        keys = Keys.generate()
        (tmp_path / (name + ".seed")).write_bytes(keys.seed)
        (tmp_path / (name + ".pub")).write_bytes(keys.public_raw)
        relay("init", name + ".db", "--to=" + keys.public)

    for index, (sender, receiver) in enumerate((("a", "b"), ("b", "a")), 1):
        forward, backward = receiver + ".db", sender + ".db"
        source, delivered = sender + ".amc", receiver + ".in"
        proof, returned = receiver + ".ack", sender + ".return"
        script = Path(__file__).resolve()
        digest = run(script, "send", sender, receiver, source, proof)
        item = relay("put", forward, source, "--ttl", "180")
        assert item["id"] == digest and item["state"] == "spooled"
        assert relay("put", forward, source, "--ttl", "600") == item
        assert relay("checkpoint", forward)["queued"] == index
        assert relay("export", forward, digest, delivered)["state"] == "exported_unknown"
        assert (tmp_path / delivered).read_bytes() == (tmp_path / source).read_bytes()
        run(script, "interrupt", receiver, sender, delivered, proof, rc=19)
        assert not (tmp_path / proof).exists()
        assert run(script, "outcome", sender, receiver, source, returned) == "waiting"
        assert run(script, "receive", receiver, sender, delivered, proof) == "duplicate"
        ack = relay("put", backward, proof, "--ttl", "180")
        assert relay("export", backward, ack["id"], returned)["state"] == "exported_unknown"
        assert (tmp_path / returned).read_bytes() == (tmp_path / proof).read_bytes()
        assert run(script, "outcome", sender, receiver, source, returned) == "waiting"
        assert run(script, "confirm", sender, receiver, source, returned) == "confirmed"
        assert run(script, "outcome", sender, receiver, source, returned) == "confirmed"
        for lane in (forward, backward):
            stats = relay("stats", lane)
            assert stats["confirmed"] == 0 and stats["queued"] == index

"""Manage a local opaque queue. Only the original endpoints can verify delivery."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time

from aamio import carry_state
from aamio.crypto import Keys
from . import spool


def demo():
    with tempfile.TemporaryDirectory() as root:
        forward, backward = Path(root) / "to.db", Path(root) / "from.db"
        a, b = Keys.generate(), Keys.generate()
        spool.init(forward, b.public)
        spool.init(backward, a.public)
        profile = carry_state.profile(challenge=False, accept_unchallenged=True)
        sender, receiver = carry_state.CarryState(a), carry_state.CarryState(b)
        now = int(time.time())
        session = sender.one_way(b.public_raw, now + 300)
        raw = sender.send(b.public_raw, session, b"test", profile)
        ident = spool.put(forward, raw, 300)["id"]
        mark = carry_state.mark(b.public_raw, session, 1)
        _, proof, _ = receiver.deliver(spool.read(forward, ident), [a.public_raw], profile, 1, now)
        ack = spool.put(backward, proof, 300)["id"]
        before = sender.outcome(mark)
        sender.deliver(spool.read(backward, ack), [b.public_raw], profile, 2, now)
        return {"demo": True, "before_return": before, "sender_after_return": sender.outcome(mark),
                "relay_confirmed": spool.stats(forward)["confirmed"]}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="aamio-relay", description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    sub.add_parser("demo", help="temporary local queues and two disposable endpoints")
    ops = sub.add_parser("spool").add_subparsers(dest="op", required=True)
    for op in ("init", "put", "export", "drop", "stats", "list", "checkpoint"):
        help_text = "persist trusted current time, prevent rollback, keep every row" if op == "checkpoint" else None
        cmd = ops.add_parser(op, allow_abbrev=False, help=help_text, description=help_text)
        cmd.add_argument("db", type=Path)
        if op == "init":
            cmd.add_argument("--to", required=True, help="recipient public key, use --to=KEY")
        if op == "put":
            cmd.add_argument("file", type=Path)
            cmd.add_argument("--ttl", type=int, required=True, help="local retention in seconds (1..604800)")
        if op in ("export", "drop"):
            cmd.add_argument("digest")
        if op == "export":
            cmd.add_argument("target", type=Path)
    arg = parser.parse_args(argv)
    try:
        if arg.mode == "demo":
            result = demo()
        elif arg.op == "init":
            spool.init(arg.db, arg.to)
            result = {"state": "initialized"}
        elif arg.op == "put":
            with arg.file.open("rb") as handle:
                result = spool.put(arg.db, handle.read(spool.MAX_BYTES + 1), arg.ttl)
        elif arg.op == "export":
            result = spool.export(arg.db, arg.digest, arg.target)
        elif arg.op == "checkpoint":
            result = spool.checkpoint(arg.db)
        elif arg.op == "drop":
            result = spool.drop(arg.db, arg.digest)
        elif arg.op == "stats":
            result = spool.stats(arg.db)
        else:
            result = spool.inventory(arg.db)
    except (ValueError, OSError, sqlite3.Error, TypeError) as exc:
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        print(json.dumps({"error": reason}), file=sys.stderr)
        return 2
    print(json.dumps(result))
    return 0


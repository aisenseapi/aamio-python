"""Manage a local opaque queue. Only the original endpoints can verify delivery."""
import argparse
import contextlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile

from . import spool


def _aamio(home, *words):
    """One aamio command on one of the demo's homes, as the command line runs it: its answer, read as JSON."""
    from aamio import cli as aamio_cli

    said, told = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(said), contextlib.redirect_stderr(told):
        code = aamio_cli.main(["--home", str(home), "--host", "http://127.0.0.1:9"] + [str(word) for word in words])
    try:
        answer = json.loads(said.getvalue())
    except ValueError:
        answer = None
    if code != 0:
        why = answer.get("error_code") if isinstance(answer, dict) else told.getvalue().strip()
        raise ValueError("aamio %s: %s" % (" ".join(str(word) for word in words[:2]), why or code))
    return answer


def _status(home, mark):
    return next(row["status"] for row in _aamio(home, "carry", "list")["exported"] if row["mark"] == mark)


def demo():
    """Two disposable homes with the relay between them, and the core's own commands at each end (aamio carry, from 0.7.19)."""
    with tempfile.TemporaryDirectory() as root:
        root = Path(root)
        a, b = root / "a", root / "b"
        key_a, key_b = _aamio(a, "whoami")["key"], _aamio(b, "whoami")["key"]
        _aamio(a, "partner", "add", "b", key_b)
        _aamio(b, "partner", "add", "a", key_a)
        _aamio(b, "carry", "allow", "a")
        for name in ("out", "in", "receipts", "back", "unused"):
            (root / name).mkdir()
        forward, backward = root / "to.db", root / "from.db"
        spool.init(forward, key_b)
        spool.init(backward, key_a)
        sent = _aamio(a, "carry", "export", "b", "test", "--out", root / "out" / "m.amc", "--valid", "600")
        ident = spool.put(forward, (root / "out" / "m.amc").read_bytes(), 300)["id"]
        spool.export(forward, ident, root / "in" / "m.amc")
        taken = _aamio(b, "carry", "import", root / "in" / "m.amc", "--from", "a", "--receipts", root / "receipts")
        ack = spool.put(backward, Path(taken["files"][0]["receipt"]).read_bytes(), 300)["id"]
        spool.export(backward, ack, root / "back" / "r.amc")
        before = _status(a, sent["mark"])
        _aamio(a, "carry", "import", root / "back" / "r.amc", "--from", "b", "--receipts", root / "unused")
        return {"demo": True, "before_return": before, "sender_after_return": _status(a, sent["mark"]),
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


"""An expiring, explicitly configured sealed link using two tagged serial modems."""
import argparse
import json
import sys
import time

from aamio import carry
from aamio.crypto import b64url, is_key, unb64url

from .bridge import Bridge, Link, DEFAULT
from .demo import link_demo
from .modem import serve


def layout(raw):
    try:
        frame, count, buffer, rate = map(int, raw.split(","))
        return Link(frame, count, buffer, rate)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected FRAME,COUNT,BUFFER,BYTES_PER_SECOND") from exc


def arguments(argv):
    p = argparse.ArgumentParser(prog="aamio-bridge", description=__doc__)
    commands = p.add_subparsers(dest="profile", required=True)
    commands.add_parser("demo", help="two local carry peers with disposable identities")
    link = commands.add_parser("link", help="volatile handoff between tagged serial ports").add_subparsers(dest="action", required=True)
    for action in ("limits", "run"):
        cmd = link.add_parser(action)
        cmd.add_argument("--left-key", required=True, help="left peer public key")
        cmd.add_argument("--right-key", required=True, help="right peer public key")
        cmd.add_argument("--expires", type=int, required=True, help="UTC epoch seconds")
        for side in ("left", "right"):
            cmd.add_argument("--" + side + "-layout", type=layout, default=DEFAULT,
                             metavar="FRAME,COUNT,BUFFER,RATE", help="defaults to 240,8,1848,1000")
        if action == "run":
            cmd.add_argument("--left-port", required=True)
            cmd.add_argument("--right-port", required=True)
            cmd.add_argument("--baud", type=int, default=115200)
            cmd.add_argument("--monitor", action="store_true",
                             help="write aggregate JSON lines to stdout at start, every 10 seconds and at stop")

    # Base64url values can start with a dash.
    args = []
    for arg in argv:
        if arg.startswith("-") and is_key(arg) and args and args[-1] in ("--left-key", "--right-key"):
            args[-1] += "=" + arg
        else:
            args.append(arg)
    return p.parse_args(args)


def _hint(key):
    if not is_key(key) or b64url(unb64url(key)) != key:
        raise ValueError("bad_key")
    raw = unb64url(key)
    try:
        carry.curve_public(raw)  # Reject points unsuitable for a sealed carry connection.
    except (ValueError, RuntimeError) as exc:
        raise ValueError("bad_key") from exc
    return carry.hint(raw)


def monitor(status, state):
    """Counts of whole envelopes on this process, without route or peer data."""
    return {"version": 1, "kind": "bridge", "observed_at": int(time.time()), "state": state,
            "queued": sum(q["count"] for q in status["queues"].values()),
            "handed_over": status["events"].get("handed_over", 0),
            "tx_unknown": status["events"].get("tx_unknown", 0)}


def emit(row):
    print(json.dumps(row, sort_keys=True), flush=True)


def execute(a):
    if a.profile == "demo":
        emit({"link": link_demo()})
        return
    bridge = Bridge(_hint(a.left_key), _hint(a.right_key), a.expires, left=a.left_layout, right=a.right_layout)
    if a.action == "limits":
        emit(bridge.status())
        return

    def report(status):
        if a.monitor:
            if not status["closed"]:
                emit(monitor(status, "up"))
        else:
            emit(status)

    try:
        result = serve(bridge, a.left_port, a.right_port, a.baud, report=report)
    finally:
        if a.monitor:
            emit(monitor(bridge.status(), "stopped"))
    if not a.monitor:
        emit(result)


def main():
    args = arguments(sys.argv[1:])
    try:
        execute(args)
    except (OSError, ValueError) as exc:
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        print(json.dumps({"error": reason}), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return 0

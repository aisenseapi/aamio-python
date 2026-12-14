"""Read the local status of selected aamio homes. No network calls, no lock and no identity."""
import argparse
import json
import sys
import time

from .model import History, describe, home_reader, media, sources


def terminal(sample):
    lines = ["Aamio  |  " + time.strftime("%H:%M:%S", time.localtime(sample["observed_at"]))]
    for label, row in sample["nodes"].items():
        status = row["state"]
        if "recorded_at" in row:
            status = time.strftime("recorded %Y-%m-%d %H:%M:%S", time.localtime(row["recorded_at"]))
        if row.get("restarts"):
            status += f' (owner replaced {row["restarts"]} times)'
        lines.append(f'{label}  {row["kind"]}  {status}   {describe(row)}')
        for name, total, confirmed, unknown, queued, handed, size, latency in media(row):
            lines.append(f"    {name}  {confirmed} confirmed from {total} returned calls  {unknown} unknown  "
                         f"{queued} queued  {handed} handed over  {size} B  mean {latency}")
    lines.extend("! " + alert for alert in sample["alerts"])
    lines.extend("- cleared: " + alert for alert in sample.get("cleared_alerts", ()))
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    # Homes only in this version. The model also reads captured feeds and recorded results, for programs that write
    # them; the command line takes those when the programs that write them are released.
    parser.add_argument("--home", action="append", default=[], metavar="LABEL=DIR", help="read a monitored home, repeatable")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--gui", action="store_true", help="local Tk dashboard and 120-sample history")
    mode.add_argument("--watch", action="store_true", help="continue until interrupted")
    parser.add_argument("--interval", type=int, default=2, help="seconds per reading (1..30)")
    parser.add_argument("--json", action="store_true", help="one JSON object per sample")
    args = parser.parse_args(argv)
    if not 1 <= args.interval <= 30:
        parser.error("--interval must be 1 to 30")
    try:
        if args.gui and args.json:
            parser.error("choose --gui or --json")
        if args.home:
            try:
                home_reader()
            except ImportError:
                print("--home requires an aamio core with local status: install aamio 0.7.11 or later beside this program.",
                      file=sys.stderr)
                return 2
        hist = History(sources(args.home, []))
        if args.gui:
            # Only the window's own failures are said as a missing display.
            try:
                from .window import run
            except ImportError:
                print("A local Tk display is needed for --gui. Try --watch.", file=sys.stderr)
                return 2
            try:
                run(hist, args.interval)
            except RuntimeError:
                print("A local Tk display is needed for --gui. Try --watch.", file=sys.stderr)
                return 2
            return 0
        while True:
            sample = hist.poll()
            print(json.dumps(sample, separators=(",", ":")) if args.json else terminal(sample), flush=True)
            if not args.watch:
                return 1 if sample["alerts"] else 0
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RecursionError):
        print("Check the labels and folders: one --home LABEL=DIR for each home, up to 24.", file=sys.stderr)
        return 2

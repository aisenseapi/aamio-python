"""Contract 2. One request per process. No network or access to the AAMIO identity."""
import json
from pathlib import Path
import sys

from . import NAME, __version__
from . import files


def result(value, code=0):
    return {"result": value, "exit_code": code, "is_error": bool(code)}


def refused(reason, fix):
    return result({"reason": reason, "fix": fix}, 2)


def handle(request):
    try:
        if not isinstance(request, dict) or request.get("aamio_addon") != 2:
            return refused("contract", "Use AAMIO add-on contract 2.")
        kind, name = request.get("kind"), request.get("name")
        if kind == "probe":
            return result({"ok": True, "aamio_addon": 2, "name": NAME, "version": __version__})
        if kind == "tool" and name == "aamio_addon_files_inspect":
            name = "inspect"
        elif kind != "command":
            return refused("unknown_call", "Use a command or tool from the files manifest.")
        args = request["arguments"]
        if name == "offer":
            return result(files.offer(args["path"]))
        if name in {"inspect", "pack", "save"}:
            agreement = files.inspect(json.loads(args["offer"]))
            if name == "inspect":
                return result(agreement)
            if name == "pack":
                return result(files.pack(args["path"], agreement))
            with Path(args["packet"]).open("rb") as f:
                raw = f.read(32769)
            if len(raw) > 32768:
                return refused("packet_limit", "Use a packet JSON file of at most 32768 bytes.")
            return result(files.store(agreement, json.loads(raw), args["directory"]))
        return refused("unknown_call", "See aamio addon files --help.")
    except files.Invalid as e:
        return refused(e.reason, str(e))
    except OSError as e:
        return refused("file_io", "Check the chosen local path, permissions and filesystem. " + str(e))
    except (TypeError, KeyError, ValueError, RecursionError):
        return refused("invalid_input", "Check the command arguments and the UTF-8 JSON offer and packet.")


def main():
    try:
        request = json.load(sys.stdin)
    except (ValueError, RecursionError):
        request = None
    answer = handle(request)
    print(json.dumps(answer, ensure_ascii=True))
    return answer["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())

"""One aamio contract 2 request. Signing and anchoring are CLI-only operations."""

import inspect
import json
import sys

from . import NAME, __version__, operations
from .errors import Refused, invalid


HELP = "Run aamio addon sign --help to see the commands."


def _answer(result, code=0):
    return {"result": result, "exit_code": code, "is_error": code != 0}


def _call(function, *given, **args):
    # Only the arguments are blamed on the caller. A TypeError from the work
    # itself is a fault here, and the core reports that the process failed.
    try:
        inspect.signature(function).bind(*given, **args)
    except TypeError:
        raise invalid("invalid_arguments", "Missing or unexpected signing arguments", HELP) from None
    return function(*given, **args)


def _run(kind, name, directory, args):
    if kind == "tool" and name == "aamio_addon_sign_verify":
        return _call(operations.verify_supplied, **args), 0
    if kind == "command" and name in ("keygen", "public"):
        return operations.export(directory, args.get("out"), create=name == "keygen"), 0
    if kind == "command" and name == "create":
        return _call(operations.create, directory, **args)
    if kind == "command" and name == "verify":
        return _call(operations.verify, **args)
    raise invalid("unknown_request", "Unknown signing request", HELP)


def handle(request):
    if not isinstance(request, dict) or request.get("aamio_addon") != 2:
        return _answer(invalid("contract", "Expected aamio add-on contract 2", "Run this add-on through aamio addon sign.").answer(), 2)
    kind, name = request.get("kind"), request.get("name")
    if kind == "probe":
        return _answer({"ok": True, "name": NAME, "version": __version__, "aamio_addon": 2})
    args = request.get("arguments")
    try:
        if not isinstance(args, dict):
            raise invalid("invalid_arguments", "Expected arguments", HELP)
        return _answer(*_run(kind, name, request.get("state_dir"), args))
    except Refused as exc:
        result = exc.answer()
        if name == "create":
            result["signed"] = False
        elif name not in ("keygen", "public"):
            result["signature_verified"] = False
        return _answer(result, exc.exit_code)


def main():
    try:
        request = json.load(sys.stdin)
    except (ValueError, RecursionError):
        request = None
    answer = handle(request)
    print(json.dumps(answer))
    return answer["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())

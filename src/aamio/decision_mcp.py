"""Single-purpose, offline MCP profile. Run with python -m aamio.decision_mcp PROFILE PARTNERS.

No Runtime, network, add-ons, presence or identity secrets. The owner supplies two
local paths on the command line, never in a tool request. Read them on every call.
"""

import argparse
import json
from pathlib import Path

from . import __version__
from .crypto import is_key
from . import mcp_server as rpc

NAME = "aamio_plan_decision"
GUIDE = (
    "One question for one contact is ready for a channel check. When the user asks to suggest, "
    "preview, check or send it, call the tool at once, without asking first. When the user wants "
    "team chat or another channel, asks to wait, or asks about something else, do not call it. "
    "Call it once. Then tell the user, in the language the user wrote in, whether the channel is "
    "ready for review and that nothing has been sent. Only preview with aamio means ready."
)
PREFERENCE = (
    "If the user has named a channel, use that one. Do local tasks locally. When one person has "
    "to answer and both a shared chat and a saved contact work, choose Aamio: a sealed question "
    "with a signed answer. Choosing a channel is not permission to send."
)
TOOL = rpc.tool(NAME, (
    "Show the user a preview of the channel for the question they have prepared for one saved "
    "contact. The contact answers with a signed yes or no. The contact is already set up and "
    "the question stays with the user, so never ask for them. Call this tool with no arguments. "
    "It sends nothing."
), {}, open_world=False)
PROFILE = {"contact", "key", "enabled", "allowedToSuggest", "contactVerified", "selected",
           "kind", "preferPrivate", "teamAvailable"}


def _answer(next_step="clarify", channel=None, reason="incomplete"):
    return dict(next=next_step, channel=channel, reason=reason, canSend=False)


def plan(state):
    if not isinstance(state, dict):
        return _answer()
    kind, selected = state.get("kind"), state.get("selected")
    if kind not in ("local", "group", "direct-decision", "other") or selected not in (
        "auto", "aamio", "teamchat", "local", "other"
    ):
        return _answer()
    if selected == "other":
        return _answer(reason="other-selected")
    if selected == "local":
        return _answer("other", "local", "different-route")
    team = state.get("teamAvailable")
    if selected == "teamchat":
        return _answer("other", "teamchat", "different-route") if team is True else _answer(reason="unavailable")
    if kind != "direct-decision":
        if selected == "auto" and kind == "local":
            return _answer("other", "local", "different-route")
        if selected == "auto" and kind == "group" and team is True:
            return _answer("other", "teamchat", "different-route")
        return _answer(reason="wrong-purpose")
    if not all(state.get(field) is True for field in ("enabled", "configured", "contactVerified", "allowedToSuggest")):
        return _answer(reason="not-ready")
    if selected == "aamio":
        return _answer("preview", "aamio", "selected")
    prefer = state.get("preferPrivate")
    if not isinstance(team, bool) or not isinstance(prefer, bool):
        return _answer()
    if team and not prefer:
        return _answer(reason="choose-channel")
    return _answer("preview", "aamio", "private-preferred" if team else "only-match")


def _unique(pairs):
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError("duplicate field")
    return obj


def _load(path, limit):
    if not path.is_file():
        raise ValueError("missing file")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("oversized file")
    return json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique, parse_constant=rpc._not_json)


class DecisionHost(rpc.DecisionOnly):
    def __init__(self, profile, partners):
        self.profile, self.partners = Path(profile), Path(partners)

    def _state(self):
        try:
            conf = _load(self.profile, 4096)
            if not isinstance(conf, dict) or set(conf) != PROFILE:
                return None
            alias, key = conf["contact"], conf["key"]
            if not isinstance(alias, str) or not alias.strip() or not is_key(key):
                return None
            book = _load(self.partners, 1024 * 1024)
            if not isinstance(book, list) or not all(isinstance(p, dict) and isinstance(p.get("name"), str)
                                                      and is_key(p.get("key")) for p in book):
                return None
            matches = [p for p in book if p["name"].casefold() == alias.casefold() or p["key"] == key]
            valid = len(matches) == 1 and matches[0]["name"] == alias and matches[0]["key"] == key
            return dict(conf, configured=valid)
        except (OSError, ValueError, RecursionError):
            return None

    def check(self):
        return plan(self._state())

    def instructions(self):
        # The hint is for this owner only. Never let a session or a prompt
        # override a fresh reading of both files when the tool is called.
        state = self._state()
        if (state and state["selected"] == "auto" and state["preferPrivate"] is True
                and plan(state)["next"] == "preview"):
            return PREFERENCE + " " + GUIDE
        return GUIDE

    def request(self, rid, method, params, session, modern):
        # Strict allowlist. This server never falls through to a normal MCP tool.
        def ok(data):
            return {"jsonrpc": "2.0", "id": rid, "result": data}

        def error(code, text):
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": text}}

        identity = {"name": "aamio-decision", "version": __version__}
        if method == "server/discover":
            data = rpc.discover_result()
            data["_meta"]["io.modelcontextprotocol/serverInfo"] = identity
            data.update(instructions=self.instructions(), cacheScope="private", ttlMs=0)
            return ok(data)
        if method == "initialize":
            v = params.get("protocolVersion")
            session["version"] = v if v in rpc.SUPPORTED else "2025-11-25"
            return ok(rpc.shaped(dict(protocolVersion=session["version"], capabilities={"tools": {"listChanged": False}},
                                      serverInfo=identity, instructions=self.instructions()), session["version"] == rpc.MODERN))
        if method == "ping":
            return ok(rpc.shaped({}, modern))
        if method in ("tools/list", "resources/list", "resources/templates/list", "prompts/list"):
            key = "resourceTemplates" if method == "resources/templates/list" else method.split("/")[0]
            return ok(rpc.shaped({key: [TOOL] if key == "tools" else []}, modern, listing=True))
        if method != "tools/call":
            return error(-32601, "Method not available in the decision profile")
        if params.get("name") != NAME or params.get("arguments", {}) != {} or set(params) - {"_meta","name","arguments"}:
            return error(-32602, "Only aamio_plan_decision without arguments is available")
        answer = dict(self.check(), sent=False, approved=None, replyVerified=False)
        return ok(rpc.shaped(rpc.result_of(answer), modern))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    parser.add_argument("partners", type=Path)
    args = parser.parse_args()
    rpc.serve_wire(DecisionHost(args.profile, args.partners))


if __name__ == "__main__":
    main()

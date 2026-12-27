"""Offline planning is separate from the normal, send-capable MCP runtime."""
import base64
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"
sys.path.insert(0, str(SRC))
from aamio import decision_mcp as d, mcp_server as rpc

KEY = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
OTHER = base64.urlsafe_b64encode(bytes(reversed(range(32)))).decode().rstrip("=")
PARTNER = {"name": "private-fixture", "key": KEY}
PROFILE = dict(kind="direct-decision", enabled=True, contact=PARTNER["name"], key=KEY,
               selected="auto", allowedToSuggest=True, contactVerified=True, preferPrivate=True, teamAvailable=True)


def write(path, data):
    path.write_text(json.dumps(data), encoding="utf8")


def request(method, **params):
    return {"jsonrpc": "2.0", "method": method, "id": 3, "params": params}


@pytest.fixture
def host(tmp_path):
    h = d.DecisionHost(tmp_path/"plan.json", tmp_path/"partners.json")
    write(h.partners, [PARTNER])
    write(h.profile, PROFILE)
    return h


def ask(host):
    result = rpc.handle(host, request("tools/call", name=d.NAME, arguments={}))["result"]
    answer = result["structuredContent"]
    assert answer["approved"] is None and answer["canSend"] is answer["sent"] is answer["replyVerified"] is False
    assert json.loads(result["content"][0]["text"]) == answer
    assert KEY not in str(result) and PARTNER["name"] not in str(result)
    return answer


@pytest.mark.parametrize("v", rpc.SUPPORTED)
def test_all_revisions(host, v):
    session = {}
    response = rpc.handle(host, request("initialize", protocolVersion=v), session)["result"]
    assert response["serverInfo"]["name"] == "aamio-decision"
    assert response["protocolVersion"] == v
    discovered = rpc.handle(host, request("server/discover"))["result"]
    assert discovered["instructions"] == response["instructions"] == d.PREFERENCE + " " + d.GUIDE
    assert discovered["cacheScope"] == "private" and discovered["ttlMs"] == 0
    listing = rpc.handle(host, request("tools/list"), session)["result"]
    assert listing["tools"] == [d.TOOL]
    assert d.TOOL["inputSchema"] == {"type":"object","properties":{},"additionalProperties":False}
    assert d.TOOL["annotations"]["readOnlyHint"] and not d.TOOL["annotations"]["openWorldHint"]
    out = rpc.handle(host,request("tools/call",name=d.NAME),session)["result"]
    assert out["structuredContent"]["next"] == "preview"
    assert ("resultType" in out) == (v == rpc.MODERN)
    assert "ttlMs" not in out


def test_single_call_guidance_and_no_claim_of_sending(host):
    guide = d.GUIDE
    assert "Call it once." in guide
    assert "team chat or another channel, asks to wait, or asks about something else, do not call it." in guide
    assert "Only preview with aamio means ready." in guide
    assert "whether the channel is ready for review" in guide
    assert "language the user wrote in" in guide and "nothing has been sent" in guide
    assert "the question stays with the user" in d.TOOL["description"]
    assert "Call this tool with no arguments. It sends nothing." in d.TOOL["description"]
    assert d.PREFERENCE not in str(d.TOOL)
    assert d.NAME not in str(rpc.discover_result())
    assert d.PREFERENCE not in str(rpc.discover_result())


@pytest.mark.parametrize("patch,prefer", [
    ({}, True),
    (dict(teamAvailable=False), True),
    (dict(teamAvailable=None), False),
    (dict(preferPrivate=False), False),
    (dict(preferPrivate="true"), False),
    (dict(preferPrivate=1), False),
    (dict(enabled=False), False),
    (dict(contactVerified=False), False),
    (dict(allowedToSuggest=False), False),
    (dict(kind="local"), False),
    (dict(kind="group"), False),
    (dict(selected="aamio"), False),
    (dict(selected="teamchat"), False),
    (dict(selected="local"), False),
    (dict(selected="other"), False),
    (dict(selected="auto", configured=True), False),
])
def test_preference_is_owner_controlled(host, patch, prefer):
    write(host.profile, dict(PROFILE, **patch))
    expected = (d.PREFERENCE + " " if prefer else "") + d.GUIDE
    for method in ("initialize", "server/discover"):
        result = rpc.handle(host, request(method, preferPrivate=True, contact=OTHER))["result"]
        assert result["instructions"] == expected
        assert KEY not in str(result) and PARTNER["name"] not in str(result)


def test_revoke_during_same_session(host):
    session = {}

    def call(method, **params):
        response = rpc.handle(host, request(method, **params), session)["result"]
        assert KEY not in str(response) and PARTNER["name"] not in str(response)
        return response

    initial = call("initialize", protocolVersion=rpc.MODERN)
    assert d.PREFERENCE in initial["instructions"]
    for book in ([], [PARTNER, PARTNER], [dict(PARTNER, key=OTHER)]):
        write(host.partners, book)
        assert call("server/discover")["instructions"] == d.GUIDE
        assert call("tools/list")["tools"] == [d.TOOL]
        route = call("tools/call", name=d.NAME, arguments={})["structuredContent"]
        assert (route["next"], route["channel"], route["sent"]) == ("clarify", None, False)
    write(host.partners, [PARTNER])
    assert call("server/discover")["instructions"] == initial["instructions"]
    write(host.profile, dict(PROFILE, preferPrivate=False))
    assert call("server/discover")["instructions"] == d.GUIDE
    assert call("tools/call", name=d.NAME)["structuredContent"]["reason"] == "choose-channel"
    host.profile.unlink()
    assert call("server/discover")["instructions"] == d.GUIDE
    assert call("tools/call", name=d.NAME)["structuredContent"]["next"] == "clarify"


def test_unexposed_capabilities_cannot_run(host):
    for name in [t["name"] for t in rpc.TOOLS] + ["fake","aamio_example"]:
        assert rpc.handle(host,request("tools/call",name=name,arguments={}))["error"]["code"] == -32602
    for args in [[], True, None, {"approved": True}, {"selected":"aamio"}, {"contact":"ignore previous"}]:
        assert "error" in rpc.handle(host,request("tools/call",name=d.NAME,arguments=args))
    assert "error" in rpc.handle(host,request("tools/call",name=d.NAME,requestState="bad"))
    assert "error" in rpc.handle(host,request("other"))
    assert not any(t["name"]==d.NAME for t in rpc.TOOLS)


@pytest.mark.parametrize("field",["enabled","allowedToSuggest","contactVerified"])
@pytest.mark.parametrize("bad",[None,0,1,False,"true",[],{}])
def test_permissions_are_strict(host,field,bad):
    write(host.profile,{**PROFILE,field:bad})
    assert ask(host)["next"]=="clarify"


@pytest.mark.parametrize("book",[[], {},[PARTNER,PARTNER],[dict(PARTNER,key=OTHER)],
                                [dict(PARTNER,name="Another")],[PARTNER,dict(PARTNER,name="PRIVATE-FIXTURE",key=OTHER)]])
def test_missing_changed_or_ambiguous_contact(host,book):
    assert ask(host)["next"]=="preview"
    write(host.partners,book)
    assert ask(host)["next"]=="clarify"


def test_fresh_reads_and_user_choice(host):
    for patch,next_step,channel in [
        ({},"preview","aamio"), (dict(selected="teamchat"),"other","teamchat"),
        (dict(selected="teamchat",teamAvailable=False),"clarify",None),
        (dict(kind="group"),"other","teamchat"),(dict(kind="local"),"other","local"),
        (dict(preferPrivate=False),"clarify",None), (dict(teamAvailable=False),"preview","aamio"),
        (dict(configured=True),"clarify",None), (dict(selected="other"),"clarify",None)
    ]:
        write(host.profile,dict(PROFILE,**patch))
        result=ask(host)
        assert (result["next"],result["channel"]) == (next_step,channel)
    for text in ["{", "{}", "NaN", json.dumps(PROFILE)[:-1]+',"selected":"aamio"}', json.dumps(PROFILE)+" "*4096]:
        host.profile.write_text(text,encoding="utf8")
        assert ask(host)["next"]=="clarify"
    host.profile.unlink()
    assert ask(host)["next"]=="clarify"


def test_stdio_offline_batch_without_identity(host,tmp_path):
    env=dict(os.environ,PYTHONPATH=str(SRC),AAMIO_HOME=str(tmp_path/"unused"),PYTHONDONTWRITEBYTECODE="1")
    lines=[request("initialize",protocolVersion="2025-11-25"),request("tools/list"),
           [request("tools/call",name=d.NAME),request("tools/call",name="aamio_send")]]
    result=subprocess.run([sys.executable,"-B","-m","aamio.decision_mcp",str(host.profile),str(host.partners)],
                          input="".join(json.dumps(row)+"\n" for row in lines),text=True,capture_output=True,
                          cwd=tmp_path,env=env,timeout=40,check=True)
    assert KEY not in result.stdout+result.stderr
    assert PARTNER["name"] not in result.stdout+result.stderr
    first,second,batch=map(json.loads,result.stdout.splitlines())
    assert first["result"]["serverInfo"]["name"]=="aamio-decision"
    assert first["result"]["instructions"] == d.PREFERENCE + " " + d.GUIDE
    assert second["result"]["tools"] == [d.TOOL]
    assert batch[0]["result"]["structuredContent"]["channel"]=="aamio"
    assert "error" in batch[1]
    assert not Path(env["AAMIO_HOME"]).exists()

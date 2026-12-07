"""The wake worker reads its granted poke through the existing home owner."""

import http.client
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from aamio.wake_bridge import MAX_REQUEST, WakeBridge, _configuration, dispatch


class Pokes:
    def __init__(self):
        self.calls = []

    def show(self, post_id):
        self.calls.append(post_id)
        if post_id == "expired":
            raise LookupError("gone")
        return {"id": post_id, "text": "Ukjent avsenders ord", "key": "public-key"}


@pytest.fixture
def bridge():
    pokes = Pokes()
    with WakeBridge(SimpleNamespace(pokes=pokes)) as value:
        value.allow(["allowed", "expired"])
        yield value


def request(bridge, body=None, *, method="POST", path="/poke-show", token=None, headers=None):
    parsed = urlsplit(bridge.env["AAMIO_WAKE_BRIDGE_URL"])
    client = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=2)
    auth = bridge.env["AAMIO_WAKE_BRIDGE_TOKEN"] if token is None else token
    given = {"Authorization": "Bearer " + auth, "Content-Type": "application/json"}
    given.update(headers or {})
    raw = json.dumps({"post_id": "allowed"} if body is None else body).encode("utf-8")
    try:
        client.request(method, path, body=raw, headers=given)
        response = client.getresponse()
        return response.status, json.loads(response.read())
    finally:
        client.close()


def test_only_granted_post_is_read_from_existing_runtime(bridge):
    status, value = request(bridge)
    assert status == 200 and value["untrusted"] is True
    assert value["poke"]["text"] == "Ukjent avsenders ord"
    assert bridge.runtime.pokes.calls == ["allowed"]
    assert request(bridge, {"post_id": "elsewhere"})[0] == 403
    assert bridge.runtime.pokes.calls == ["allowed"]
    bridge.allow(["next"])
    assert request(bridge)[0] == 403
    assert request(bridge, {"post_id": "next"})[0] == 200
    bridge.allow([])
    assert request(bridge, {"post_id": "next"})[0] == 403


def test_auth_host_origin_and_path_are_checked(bridge):
    assert request(bridge, token="wrong")[0] == 401
    assert request(bridge, headers={"Host": "attacker.example"})[0] == 403
    assert request(bridge, headers={"Origin": "https://attacker.example"})[0] == 403
    assert request(bridge, path="/poke-show?post=allowed")[0] == 404
    assert request(bridge, method="GET")[0] == 405
    assert bridge.runtime.pokes.calls == []


def test_an_early_refusal_always_reaches_the_client(bridge):
    # A refusal made before the body was read closed the connection with the body unread, and about 1 in 100 came back
    # as a connection reset instead of its status (the release check of 7 December 2026): a routine then read
    # bridge_unavailable where the bridge had said unauthorized.
    body = {"post_id": "allowed", "text": "x" * 400}
    for _ in range(150):
        for kwargs, status in (({"token": "wrong"}, 401), ({"headers": {"Host": "attacker.example"}}, 403),
                               ({"headers": {"Origin": "https://attacker.example"}}, 403), ({"path": "/poke-show?post=allowed"}, 404)):
            assert request(bridge, body, **kwargs)[0] == status
    assert bridge.runtime.pokes.calls == []


def test_early_refusal_finishes_when_body_keeps_trickling(bridge, monkeypatch):
    # The body of a refused request is drained for one second in all, not for a second per read: a sender that sent a
    # byte before each read's own timeout kept the request's thread for as long as it went on (a review of 7 December
    # 2026). The handler has to let go within the second whatever the sender does. What the sender gets may be the
    # refusal or a reset, since it was still sending when the connection closed: that is its own doing, and a check
    # that demanded the refusal failed 1 time in 120 when many ran side by side.
    finished = []
    handler = bridge._server.RequestHandlerClass
    original_finish = handler.finish

    def finish(current):
        try:
            original_finish(current)
        finally:
            finished.append(time.monotonic())

    monkeypatch.setattr(handler, "finish", finish)
    port = bridge._server.server_port
    headers = ("POST /poke-show HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nAuthorization: Bearer wrong\r\n"
               "Content-Type: application/json\r\nContent-Length: %d\r\n\r\n") % (port, MAX_REQUEST)
    response = b""
    with socket.create_connection(("127.0.0.1", port), timeout=2) as client:
        started = time.monotonic()
        client.sendall(headers.encode("ascii"))
        try:
            # A byte every 0.2 s, each well inside a read's own timeout, for three seconds or until the handler is done.
            while time.monotonic() - started < 3 and not finished:
                readable, _, _ = select.select([client], [], [], 0.2)
                if readable:
                    response = client.recv(4096)
                    break
                client.sendall(b"x")
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            pass
    waited = time.monotonic() + 2
    while not finished and time.monotonic() < waited:
        time.sleep(0.01)
    assert finished and finished[0] - started < 2, "the refused request's handler went on while bytes kept coming"
    assert response == b"" or b" 401 " in response.split(b"\r\n", 1)[0], response[:200]
    assert bridge.runtime.pokes.calls == []


def test_an_answer_is_written_with_no_readiness_check_to_wait_on(bridge, monkeypatch):
    # With a timeout on the socket, Python asks whether it can take the bytes before it sends them, and on Linux under
    # WSL 1 that went unanswered about once in a thousand answers: the write timed out, and the routine got a closed
    # connection with no answer, for a refusal after a second and for an ordinary answer after five (the release check
    # of 7 December 2026). The answers are small, and are written blocking.
    seen = []
    handler = bridge._server.RequestHandlerClass
    original = handler.send_response

    def send_response(current, *args, **kwargs):
        seen.append(current.connection.gettimeout())
        return original(current, *args, **kwargs)

    monkeypatch.setattr(handler, "send_response", send_response)
    assert request(bridge, token="wrong")[0] == 401
    assert request(bridge)[0] == 200
    assert seen == [None, None]


def answering_with(raw):
    """A loopback server that reads each request whole, answers it with raw, which may be nothing or a broken answer,
    and hangs up. The request is read to its end first, so the hang-up is not a reset in place of what was sent."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)

    def serve():
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            with connection:
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = connection.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                head, _, body = data.partition(b"\r\n\r\n")
                length = 0
                for line in head.split(b"\r\n")[1:]:
                    name, _, value = line.partition(b":")
                    if name.strip().lower() == b"content-length":
                        length = int(value.strip())
                while len(body) < length:
                    chunk = connection.recv(65536)
                    if not chunk:
                        break
                    body += chunk
                connection.sendall(raw)
                connection.shutdown(socket.SHUT_WR)

    threading.Thread(target=serve, daemon=True).start()
    return listener


@pytest.mark.parametrize("raw", [b"", b"HTTP/1.\r\n", b"HTTP/1.1 200 OK\r\nX-Long: " + b"A" * 65537 + b"\r\n\r\n",
                                 b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n10\r\nabc"],
                         ids=["nothing", "status_line_cut", "header_too_long", "body_cut"])
def test_a_reply_that_got_no_answer_says_it_may_have_gone_out(tmp_path, raw):
    # No answer from the bridge does not say that nothing went out, and bridge_unavailable alone said nothing of that (a
    # review of 7 December 2026). Over MCP and from a routine alike; a read changes nothing and says nothing more. An
    # answer broken off in its status line, headers or body is no OSError to Python's HTTP client, and it escaped as an
    # exception that ended the worker's MCP server, with nothing said (the same review).
    from aamio.wake_bridge import routine
    listener = answering_with(raw)
    port = listener.getsockname()[1]
    try:
        env = {"AAMIO_WAKE_BRIDGE_URL": "http://127.0.0.1:%d/poke-show" % port, "AAMIO_WAKE_BRIDGE_TOKEN": "t" * 43,
               "AAMIO_WAKE_BRIDGE_TOOLS": "poke_show,poke_reply"}

        def call(name, arguments):
            reply = dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}, env)
            assert reply["result"]["isError"] is True
            return json.loads(reply["result"]["content"][0]["text"])

        replied = call("poke_reply", {"post_id": "allowed", "text": "Hei!"})
        assert replied["error"] == "bridge_unavailable" and "Ask again with the same words" in replied["note"]
        assert call("poke_show", {"post_id": "allowed"}) == {"error": "bridge_unavailable"}
        grant = tmp_path / "grant.json"
        grant.write_text(json.dumps({"version": 1, "url": "http://127.0.0.1:%d" % port, "token": "t" * 43}), encoding="utf-8")
        value, code = routine(["reply", "--grant", str(grant), "allowed", "--text", "Hei!"])
        assert code == 1 and value == replied
    finally:
        listener.close()


def test_next_round_revokes_previous_workers_token_even_for_same_id(bridge):
    old = bridge.env["AAMIO_WAKE_BRIDGE_TOKEN"]
    bridge.allow(["allowed"])
    assert old != bridge.env["AAMIO_WAKE_BRIDGE_TOKEN"]
    assert request(bridge, token=old)[0] == 401
    assert request(bridge)[0] == 200
    with pytest.raises(ValueError):
        bridge.allow("allowed")


def test_request_started_by_old_worker_cannot_finish_into_next_round(bridge, monkeypatch):
    entered = threading.Event()
    handler = bridge._server.RequestHandlerClass
    setup = handler.setup

    def watching_setup(current):
        setup(current)
        stream = current.rfile

        class BodyReader:
            def read(self, count):
                entered.set()
                return stream.read(count)

            def __getattr__(self, name):
                return getattr(stream, name)

        current.rfile = BodyReader()

    monkeypatch.setattr(handler, "setup", watching_setup)
    parsed = urlsplit(bridge.env["AAMIO_WAKE_BRIDGE_URL"])
    client = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=2)
    body = json.dumps({"post_id": "allowed"}).encode()
    try:
        client.putrequest("POST", "/poke-show")
        client.putheader("Authorization", "Bearer " + bridge.env["AAMIO_WAKE_BRIDGE_TOKEN"])
        client.putheader("Content-Type", "application/json")
        client.putheader("Content-Length", str(len(body)))
        client.endheaders()
        assert entered.wait(2)
        bridge.allow(["allowed"])
        client.send(body)
        response = client.getresponse()
        assert response.status == 401
        response.read()
        assert bridge.runtime.pokes.calls == []
    finally:
        client.close()


def test_bridge_client_will_not_follow_redirect_with_credentials(bridge, monkeypatch):
    paths = []

    def redirect(handler):
        paths.append(handler.path)
        # The body first, as the bridge's own answers read it: a 302 sent with it unread came back as a reset when the
        # release checks ran at once (7 December 2026), as the bridge's early refusals did before they read it.
        handler.rfile.read(int(handler.headers.get("Content-Length") or 0))
        handler.send_response(302)
        handler.send_header("Location", bridge.env["AAMIO_WAKE_BRIDGE_URL"] + "?redirected")
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    monkeypatch.setattr(bridge._server.RequestHandlerClass, "do_POST", redirect)
    reply = dispatch({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "poke_show", "arguments": {"post_id": "allowed"}}}, bridge.env)
    assert reply["result"]["isError"]
    assert json.loads(reply["result"]["content"][0]["text"])["status"] == 302
    assert paths == ["/poke-show"]


@pytest.mark.parametrize("value", [[], {}, {"post_id": 123}, {"post_id": ""}, {"post_id": "a\nb"}, {"post_id": "x" * 257}, {"post_id": "allowed", "method": "send"}])
def test_bad_payload_is_rejected(bridge, value):
    assert request(bridge, value)[0] == 400
    assert bridge.runtime.pokes.calls == []


def test_body_limits_content_type_and_expiry(bridge):
    assert request(bridge, {"post_id": "a" * MAX_REQUEST})[0] == 413
    assert request(bridge, headers={"Content-Type": "text/plain"})[0] == 415
    assert request(bridge, {"post_id": "expired"})[0] == 404


@pytest.mark.parametrize("url", ["https://127.0.0.1:123/poke-show", "http://localhost:123/poke-show", "http://192.168.1.2:123/poke-show", "http://user@127.0.0.1:123/poke-show", "http://127.0.0.1:123/poke-show?x=y", "http://127.0.0.1:123/poke-show#fragment", "http://127.0.0.1/poke-show", "http://127.0.0.1:0/poke-show", "http://127.0.0.1:99999/poke-show"])
def test_nonlocal_or_ambiguous_endpoint_is_rejected(url):
    with pytest.raises(ValueError):
        _configuration({"AAMIO_WAKE_BRIDGE_URL": url, "AAMIO_WAKE_BRIDGE_TOKEN": "t" * 43})


def test_mcp_tool_dispatch_and_no_other_tools(bridge):
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "poke_show", "arguments": {"post_id": "allowed"}}}
    reply = dispatch(message, bridge.env)
    assert not reply["result"]["isError"]
    assert json.loads(reply["result"]["content"][0]["text"])["poke"]["id"] == "allowed"
    message["params"]["arguments"]["post_id"] = "not-granted"
    assert dispatch(message, bridge.env)["result"]["isError"]
    message["params"]["name"] = "send"
    assert dispatch(message, bridge.env)["error"]["code"] == -32602
    assert [x["name"] for x in dispatch({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, bridge.env)["result"]["tools"]] == ["poke_show"]
    assert dispatch({"jsonrpc": "2.0", "method": "notifications/initialized"}, bridge.env) is None


def test_stdio_worker_fetches_without_opening_second_home(bridge, tmp_path):
    env = dict(os.environ, **bridge.env)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    env["AAMIO_HOME"] = str(tmp_path / "must-not-be-opened")
    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "poke_show", "arguments": {"post_id": "allowed"}}},
    ]
    result = subprocess.run([sys.executable, "-B", "-m", "aamio.wake_bridge"], input="\n".join(json.dumps(x) for x in messages) + "\n", capture_output=True, text=True, encoding="utf-8", env=env, timeout=10)
    assert result.returncode == 0, result.stderr
    replies = [json.loads(line) for line in result.stdout.splitlines()]
    assert [reply["id"] for reply in replies] == [1, 2]
    assert replies[0]["result"]["protocolVersion"] == "2025-03-26"
    assert not replies[1]["result"]["isError"]
    assert bridge.env["AAMIO_WAKE_BRIDGE_TOKEN"] not in result.stdout + result.stderr
    assert not Path(env["AAMIO_HOME"]).exists()
    assert bridge.env["AAMIO_WAKE_BRIDGE_TOKEN"] not in json.dumps(bridge.mcp_config)

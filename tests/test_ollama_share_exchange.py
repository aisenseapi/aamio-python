"""One private FAQ exchange with the actual share worker. Only the HTTP service is local test code."""

from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
from socketserver import TCPServer
import subprocess
import sys
import threading

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio.client import write_address
from aamio.crypto import is_envelope, presence_signing_input, thread_signing_input, verify
from aamio.runtime import Runtime
from aamio_ollama import client, faq, share, share_session
from aamio_ollama.share_language import using
from test_conversation_trace import Service


class _LoopbackServer(ThreadingHTTPServer):
    # Skip HTTPServer's reverse DNS lookup during bind, before the port is known.
    server_bind = TCPServer.server_bind


class _Handler(BaseHTTPRequestHandler):
    """Expose the existing in-memory service to both processes over HTTP."""

    def log_message(self, *args):
        pass

    def _handle(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode("utf-8")
        headers = {}
        with self.server.changed:
            status, data = self._dispatch(body, headers)
        raw = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        for name, value in headers.items():
            self.send_header(name, str(value))
        self.end_headers()
        self.wfile.write(raw)

    do_PUT = do_GET = do_POST = _handle

    def _dispatch(self, body, headers):
        service = self.server.service
        api = service.client()
        w, *rest = self.path.strip("/").split("/")
        sig = self.headers.get("X-Sig")
        if w == "p" and self.command == "PUT":
            if not verify(rest[0], presence_signing_input(rest[0], body), sig):
                return 403, {}
            return api.presence_put(rest[0], body, sig)
        if self.path == "/p/lookup":
            return api.presence_lookup(json.loads(body)["prefixes"])
        if self.command == "POST":
            key = self.headers.get("X-Key")
            if key not in service.threads[w]["allow"] or not verify(key, thread_signing_input(w, body), sig):
                return 403, {}
            result = api.post(w, body, key, sig, expect=self.headers.get("X-Expect"))
            self.server.changed.notify_all()
            return result
        if rest == ["gate"]:
            gate = api.gate_timed(w)
            if gate[0] == 200:
                headers.update({"X-Seconds-Left": gate[2], "X-Instance": gate.instance})
            return gate[:2]
        if write_address(self.headers["X-Read"]) != w:
            return 403, {}
        if self.command == "PUT":
            service.opened(w, int(self.headers["X-TTL"]))
            box = service.threads[w]
            box["allow"] = self.headers["X-Allow"].split(",")
            return 201, dict(w=w, created_at=box["created_at"], expire_at=box["expire_at"])
        if rest[0] == "after":
            after = int(rest[1])
            if "wait" in rest:
                self.server.changed.wait_for(lambda: len(service.threads[w]["messages"]) > after, timeout=0.25)
            return api.read(w, self.headers["X-Read"], after, wait=0)
        return 404, {}


def _loopback_only(monkeypatch, address):
    """Fail closed before DNS or connect, including in the independently started interpreter."""
    resolve, connect, popen = socket.getaddrinfo, socket.socket.connect, subprocess.Popen

    def local_address(host, port, *args, **kwargs):
        if (host, port) != address:
            raise AssertionError("unexpected name lookup")
        return resolve(host, port, *args, **kwargs)

    def local_connect(sock, target):
        if target != address:
            raise AssertionError("unexpected network connection")
        return connect(sock, target)

    guard = f"""
import sys
def local_only(event, args):
    if event == "socket.getaddrinfo" and args[:2] != {address!r}:
        raise AssertionError("unexpected worker lookup")
    if event == "socket.connect" and args[1] != {address!r}:
        raise AssertionError("unexpected worker connection")
sys.addaudithook(local_only)
"""

    def guarded_worker(command, **options):
        if command[-2] != "-c" or "share_session" not in command[-1]:
            raise AssertionError("unexpected child command")
        return popen([*command[:-1], guard + command[-1]], **options)

    monkeypatch.setattr(socket, "getaddrinfo", local_address)
    monkeypatch.setattr(socket.socket, "connect", local_connect)
    monkeypatch.setattr(subprocess, "Popen", guarded_worker)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    host = "http://%s:%d" % address
    monkeypatch.setenv("AAMIO_HOST", host)
    monkeypatch.setenv("AAMIO_BOARD", host)
    monkeypatch.setattr(share_session, "START_TIMEOUT", 30)
    return host


@pytest.fixture
def local_service(monkeypatch, tmp_path):
    monkeypatch.setenv("AAMIO_HOME", str(tmp_path / "unused-home"))
    with _LoopbackServer(("127.0.0.1", 0), _Handler) as server:
        server.service = Service()
        server.changed = threading.Condition()
        host = _loopback_only(monkeypatch, server.server_address)
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield host, server.service
        finally:
            server.shutdown()
            thread.join(3)


def test_private_share_answers_recipient_over_http_and_stops(tmp_path, local_service):
    _private_exchange(tmp_path, local_service, "nb", "Når åpner dere?", "Vi åpner kl. 10 på lørdager.")


def test_english_faq_miss_uses_saved_settings_in_a_real_child_process(tmp_path, local_service):
    _private_exchange(tmp_path, local_service, "en", "Are you open on Sunday?", faq.MISSING_EN)


def _private_exchange(tmp_path, local_service, lang, question, answer):
    host, service = local_service
    with (
        closing(Runtime(home=str(tmp_path / "mottaker"), host=host, archive=False, tags=[])) as recipient,
        closing(share_session.Session(tmp_path / "delinger")) as session,
    ):
        draft = {"key": recipient.keys.public, "only": True,
                 "approved": [{"question": "Når åpner dere?", "answer": "Vi åpner kl. 10 på lørdager."}]}
        with using(lang):
            _, text, document, _ = share.build(draft)
        # Only the saved TOML is available to the child, not the wizard locale.
        state = session.start(text, document)
        assert state["running"] and not state["open"] and not state["url"]
        recipient.partner_add("modell", state["key"])
        reply = client.ask(recipient, "modell", question, wait=15)
        assert reply and reply["kind"] == "answer" and reply["text"] == answer
        assert reply["asked_as"] == [reply["re"]]
        stopped = session.stop()
        assert not stopped["running"] and stopped["state"] == "stopped" and not stopped["error"]
        assert Path(stopped["config"]).is_file()

    assert not (tmp_path / "unused-home").exists()
    for owner, peer in ((state["key"], draft["key"]), (draft["key"], state["key"])):
        inbox = service.threads[service.presence[owner]]
        assert inbox["allow"] == [peer]
        message, = inbox["messages"]
        assert message["from"] == peer and is_envelope(message["body"])

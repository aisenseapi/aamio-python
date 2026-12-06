"""Opt-in proof with a real local model, real Runtime and real HTTP SSE transport.

The board is a loopback fixture supplying a synthetic post, not a post sent to the public service. The model is the
operator's existing local Ollama. No field identity, bot configuration or production server is changed. Run with
AAMIO_WAKE_LIVE=1; the ordinary suite skips this bounded hardware/integration check. A separate local model server
can be selected with AAMIO_WAKE_TEST_OLLAMA_PORT and AAMIO_WAKE_TEST_OLLAMA_MODEL.
"""

import json
import os
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from aamio.client import AamioClient
from aamio.crypto import Keys
from aamio.runtime import Runtime
from aamio.wake import read_status
from aamio.wake_ollama import OllamaAdapter

pytestmark = pytest.mark.skipif(os.environ.get("AAMIO_WAKE_LIVE") != "1",
                                reason="real local Ollama acceptance is opt-in with AAMIO_WAKE_LIVE=1")


def wait_until(predicate, seconds, description):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        found = predicate()
        if found:
            return found
        time.sleep(0.05)
    raise AssertionError("timed out waiting for " + description)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, *args):
        pass  # Closing the listener deliberately breaks its HTTP stream.


class LocalBoard:
    def __init__(self):
        self.release_post = threading.Event()
        self.drop_first = threading.Event()
        self.closed = threading.Event()
        self.requests = []
        self.post = None
        self.lock = threading.Lock()
        board = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def event(self, name, data, sequence=None):
                text = "event: %s\ndata: %s\n" % (name, json.dumps(data))
                if sequence is not None:
                    text += "id: %d\n" % sequence
                self.wfile.write((text + "\n").encode())
                self.wfile.flush()

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
                with board.lock:
                    board.requests.append({"method": "POST", "path": self.path, "body": body,
                                           "accept": self.headers.get("Accept")})
                    number = len(board.requests)
                if self.path != "/watch":
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(b"retry: 1000\n\n")
                self.event("ready", {"stream": 1, "next": body.get("after", 0)})
                self.event("caught_up", {"next": body.get("after", 0), "live": [0]}, body.get("after", 0))
                while not board.closed.is_set() and not board.release_post.wait(0.1):
                    self.wfile.write(b": ka\n\n")
                    self.wfile.flush()
                if board.closed.is_set():
                    return
                # Replay even when after=1: the receiver must deduplicate the post, including after restart.
                self.event("post", {"places": [0], "post": board.post}, 1)
                self.event("caught_up", {"next": 1, "live": [1]}, 1)
                while not board.closed.wait(0.1):
                    if number == 1 and board.drop_first.is_set():
                        return
                    self.wfile.write(b": ka\n\n")
                    self.wfile.flush()

            def do_GET(self):
                with board.lock:
                    board.requests.append({"method": "GET", "path": self.path})
                self.send_error(404)

        self.server = Server(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.url = "http://127.0.0.1:%d" % self.server.server_port

    def close(self):
        self.closed.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(3)


def test_real_local_ollama_wakes_from_http_sse_and_reuses_answer_after_disconnect_and_restart(tmp_path, monkeypatch):
    """Synthetic local SSE -> real saved poke -> real model tool read -> saved answer -> runtime restart/replay."""
    board = LocalBoard()
    home = tmp_path / "isolated-wake-home"
    runtime = None
    model_starts, tool_reads, consumed = [], [], []
    original_perform = OllamaAdapter.perform

    def counted_perform(adapter, request):
        model_starts.append(request.wake_id)
        # A regression must fail without spending another long generation on the same wake.
        assert len(model_starts) == 1, "replayed poke attempted a second model round"
        return original_perform(adapter, request)

    monkeypatch.setattr(OllamaAdapter, "perform", counted_perform)

    def open_runtime():
        owner = Runtime(home=str(home), host=board.url)
        owner.client = AamioClient(host=board.url, board=board.url, verifyum=board.url)
        show, keep = owner.pokes.show, owner.pokes._keep

        def counted_show(post_id):
            tool_reads.append(post_id)
            return show(post_id)

        def counted_keep(*args, **kwargs):
            result = keep(*args, **kwargs)
            consumed.append(args[0]["id"])
            return result

        monkeypatch.setattr(owner.pokes, "show", counted_show)
        monkeypatch.setattr(owner.pokes, "_keep", counted_keep)
        return owner

    started = time.monotonic()
    try:
        runtime = open_runtime()
        identity = runtime.keys.public
        # This trusted owner task is configuration. The stranger's words are absent from the first model prompt.
        runtime._save_json("wake.json", {
            "enabled": True, "target": "ollama",
            "model": os.environ.get("AAMIO_WAKE_TEST_OLLAMA_MODEL", "qwen3:4b"),
            "port": int(os.environ.get("AAMIO_WAKE_TEST_OLLAMA_PORT", "11434")),
            "timeout": 300, "num_predict": 4096, "think": True, "temperature": 0.6,
            "system": "Read the one poke assigned to this wake with poke_show exactly once, then answer its "
                      "question in one short Norwegian sentence.",
        })
        control_word = "felt-" + uuid.uuid4().hex[:8]
        board.post = {"id": "local-sse-wake-" + uuid.uuid4().hex[:8], "seq": 1, "kind": "need", "key": Keys.generate().public,
                      "tags": ["poke." + runtime.keys.hash[:8]], "expire_at": int(time.time()) + 1800,
                      "title": "Feltprøve", "text": "Hva er to pluss to? Svar kort på norsk og ta med kontrollordet "
                                                   + control_word + "."}
        runtime._start_pokes()
        wait_until(lambda: board.requests, 10, "idle SSE listener")
        assert read_status(home) == [] and model_starts == [] and tool_reads == []
        assert runtime.channels == {}, "listening must not open an inbox"

        board.release_post.set()
        wait_until(lambda: model_starts, 15, "automatic model start after the saved poke")
        queued = read_status(home)
        assert len(queued) == 1 and queued[0]["state"] == "dispatching"
        assert "text" not in queued[0]["context"]["pokes"][0]
        board.drop_first.set()  # Break the notification connection while the actual model is still working.
        wait_until(lambda: len(consumed) >= 2, 15, "SSE reconnect and repeated post during generation")
        assert len(model_starts) == 1

        def ended():
            rows = read_status(home)
            return rows[0] if rows and rows[0]["state"] in ("completed", "failed", "uncertain") else None

        first = wait_until(ended, 350, "finished local model round")
        diagnostic = {"state": first["state"], "result": first["result"], "error": first["error"],
                      "model_rounds": len(model_starts), "tool_reads": len(tool_reads),
                      "stream_posts_seen": len(consumed)}
        if first["state"] != "completed":
            print(json.dumps({"proof": "incomplete local SSE and real Ollama acceptance", **diagnostic,
                              "seconds": round(time.monotonic() - started, 3), "restart_checked": False}))
        assert first["state"] == "completed", diagnostic
        output = first["result"]["output"].strip().casefold()
        assert "fire" in output or "4" in output, "the model must answer the actual question fetched through Aamio"
        assert control_word in output, "the model must read the nonce that was available only in the fetched text"
        assert tool_reads == [board.post["id"]]
        assert first["result"]["tool_calls"] == [{"name": "poke_show", "post_id": board.post["id"]}]
        assert len(model_starts) == 1
        runtime.close()
        assert runtime.home_released and not runtime.poke_listener.is_alive()
        runtime = None

        before_replay = len(consumed)
        runtime = open_runtime()
        assert runtime.keys.public == identity
        runtime._start_pokes()
        wait_until(lambda: len(consumed) > before_replay, 15, "same post after reopening the saved home")
        assert runtime.__dict__["_wake_service"].step() is False
        after = read_status(home)
        assert len(after) == 1 and after[0]["state"] == "completed"
        assert after[0]["wake_id"] == first["wake_id"] and after[0]["result"] == first["result"]
        assert len(model_starts) == 1 and tool_reads == [board.post["id"]]
        assert all(r["method"] == "POST" and r["path"] == "/watch" for r in board.requests)
        assert all(r["accept"] == "text/event-stream" for r in board.requests)
        assert board.requests[-1]["body"]["after"] == 1
        assert runtime.channels == {}
        print(json.dumps({"proof": "local synthetic HTTP SSE and real Ollama; completed-round restart", 
                          "seconds": round(time.monotonic() - started, 3), "model": first["result"]["model"],
                          "output": first["result"]["output"], "model_rounds": len(model_starts),
                          "tool_reads": len(tool_reads), "streams": len(board.requests),
                          "same_result_after_restart": True}, ensure_ascii=True))
    finally:
        if runtime is not None:
            runtime.close()
        board.close()

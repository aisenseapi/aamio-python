"""A stand-in for Ollama on 127.0.0.1, for the aamio-ollama tests.

It answers /api/chat and /api/tags with the answer, status and delay a test sets, and keeps every chat request it got,
so a test can count how often the model was asked and see exactly what reached it. /api/show says where a model's
weights are, as Ollama 0.40 does: a format of local weights, and remote_host and remote_model only for a model it runs
in its cloud. Nothing leaves 127.0.0.1.
"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # A client that gave up before a slow answer was written is what a timeout test makes on purpose.
        pass


class FakeOllama:
    def __init__(self, answer="Fire.", models=("test:1b",)):
        self.answer = answer
        self.models = list(models)
        self.status = 200
        self.raw = None
        self.done = True
        self.delay = 0.0
        self.calls = []
        # What /api/show says about an installed model, and every show request it got.
        self.format = "gguf"
        self.remote = {}
        self.shows = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, body):
                data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if self.path == "/api/tags":
                    self._send(200, {"models": [{"name": name, "model": name} for name in fake.models]})
                else:
                    self._send(404, {"error": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length) or b"{}")
                if self.path == "/api/show":
                    fake.shows.append(payload)
                    if payload.get("model") not in fake.models:
                        return self._send(404, {"error": "model '%s' not found" % payload.get("model")})
                    details = {"family": "test"} if fake.format is None else {"family": "test", "format": fake.format}
                    return self._send(200, dict({"modelfile": "FROM test", "details": details}, **fake.remote))
                fake.calls.append(payload)
                if fake.delay:
                    time.sleep(fake.delay)
                if self.path != "/api/chat":
                    return self._send(404, {"error": "not found"})
                if fake.raw is not None:
                    return self._send(fake.status, fake.raw)
                if payload.get("model") not in fake.models:
                    return self._send(404, {"error": "model '%s' not found" % payload.get("model")})
                if fake.status != 200:
                    return self._send(fake.status, {"error": "busy"})
                answer = fake.answer(payload) if callable(fake.answer) else fake.answer
                self._send(200, {"model": payload.get("model"), "message": {"role": "assistant", "content": answer}, "done": fake.done})

        self.server = _Server(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()

    @property
    def port(self):
        return self.server.server_address[1]

    def questions(self):
        """The user message of each chat request, in the order they came."""
        return [next(m["content"] for m in call["messages"] if m["role"] == "user") for call in self.calls]

    def close(self):
        self.server.shutdown()
        self.server.server_close()

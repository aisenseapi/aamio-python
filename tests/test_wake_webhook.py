"""A wake handed to Grok's routine by a signed webhook, and followed through the routine's receipt to its end.

The webhook is a server on 127.0.0.1 that answers what a test says, or reads the request and answers nothing, or is not
there at all. The routine's side is aamio.wake_receipts on the same disk, as on the host. Nothing here reaches another
machine. The rules under test are the plan's: an answer of 2xx is handed over and never completed; an unknown outcome
is uncertain and never sent again, whatever time passes; only a receipt of this very wake ends it.
"""

import hashlib
import hmac
import json
import socket
import sqlite3
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

sys.path.insert(0, "src")

from aamio.wake import NOT_REACHED_TRIES, SCHEMA, WakeQueue, WakeService, configuration
from aamio.wake_receipts import ReceiptStore, canonical_metadata
from test_scopes import build

SECRET = "whsec_test_only_not_a_real_secret"


class Hook:
    """The routine's webhook: records each request whole, and answers with self.answer, or not at all ("drop")."""

    def __init__(self):
        self.requests = []
        self.answer = 200
        hook = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                hook.requests.append({"path": self.path, "headers": dict(self.headers), "body": body})
                if hook.answer == "drop":
                    return  # HTTP/1.0: the connection closes with no answer at all
                self.send_response(hook.answer)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return "http://127.0.0.1:%d/hook" % self.server.server_port

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def hook():
    one = Hook()
    yield one
    one.close()


def poke(pid="one", places=("open",), live=600):
    return {"id": pid, "from": "stranger", "hash_prefix": "12345678", "places": list(places), "expire_at": int(time.time()) + live}


def enqueue(queue, pid="one", places=("open",), live=600):
    queue.prepare("grok", [poke(pid, places, live)])
    queue.saved("grok", [pid])


def grok(tmp_path, url):
    runtime = build(str(tmp_path))
    (tmp_path / "webhook_url").write_text(url + "\n", encoding="utf-8")
    (tmp_path / "webhook_secret").write_text(SECRET + "\n", encoding="utf-8")
    config = {"enabled": True, "target": "grok", "url_file": str(tmp_path / "webhook_url"), "secret_file": str(tmp_path / "webhook_secret"),
              "receipts": str(tmp_path / "receipts.sqlite"), "timeout": 5}
    service = WakeService(runtime, config)
    runtime.logged = []
    runtime.log = lambda text: runtime.logged.append(text)
    return runtime, service


def routine(service):
    """The routine's side, configured by the owner with the same home and target."""
    return ReceiptStore(service.config["receipts"], home=service.rt.keys.hash, target="grok")


def row(service, wake_id=None):
    rows = service.queue.rows()
    return rows[0] if wake_id is None else next(one for one in rows if one["wake_id"] == wake_id)


# ------------------------------------------------------------------------------------------------ handed over --

def test_a_wake_is_handed_over_once_signed_with_ids_and_prefixes_and_no_words(tmp_path, hook):
    runtime, service = grok(tmp_path, hook.url)
    enqueue(service.queue)
    assert service.step() is True
    assert len(hook.requests) == 1
    sent = hook.requests[0]
    round_ = row(service)
    assert round_["state"] == "dispatching" and round_["dispatch_kind"] == "webhook" and round_["dispatch_phase"] == "submitted"
    assert round_["wire_wake_id"] == "wk-" + round_["wake_id"] and sent["headers"]["Idempotency-Key"] == round_["wire_wake_id"]
    stamp, mac = (part.split("=", 1)[1] for part in sent["headers"]["Stripe-Signature"].split(","))
    assert hmac.compare_digest(mac, hmac.new(SECRET.encode(), stamp.encode() + b"." + sent["body"], hashlib.sha256).hexdigest())
    body = json.loads(sent["body"])
    assert body == {"wake_id": round_["wire_wake_id"], "target": "grok", "post_ids": ["one"],
                    "posts": [{"post_id": "one", "sender_prefix": "12345678"}], "sender_prefix": "12345678"}
    assert round_["payload_sha256"] == canonical_metadata(body, "grok")[2]
    assert SECRET.encode() not in sent["body"] and b"title" not in sent["body"] and b"text" not in sent["body"]
    assert service.step() is False and len(hook.requests) == 1, "no receipt yet: nothing more, and nothing sent again"


def test_an_answer_of_200_is_not_completed_and_the_routines_receipt_ends_the_round(tmp_path, hook):
    runtime, service = grok(tmp_path, hook.url)
    enqueue(service.queue, "one")
    enqueue(service.queue, "two")
    assert service.step()
    first = row(service, next(r["wake_id"] for r in service.queue.rows() if r["state"] == "dispatching"))
    claim = routine(service).claim(json.loads(hook.requests[0]["body"]), provider_request_id="request-uuid-1")
    assert claim["claimed"]
    assert service.step() is True
    accepted = row(service, first["wake_id"])
    assert accepted["state"] == "dispatching" and accepted["dispatch_phase"] == "accepted" and accepted["provider_request_id"] == "request-uuid-1"
    assert service.step() is False and len(hook.requests) == 1, "the second poke waits while the first is accepted"
    routine(service).finish(claim["wake_id"], claim["claim_token"], state="completed", result={"summary": "contact wanted"})
    assert service.step() is True
    done = row(service, first["wake_id"])
    assert done["state"] == "completed" and done["result"] == {"summary": "contact wanted"}
    assert service.step() is True and len(hook.requests) == 2, "the next poke is handed over once the first has ended"


def test_a_lost_answer_is_uncertain_never_sent_again_and_a_late_receipt_ends_it(tmp_path, hook, monkeypatch):
    runtime, service = grok(tmp_path, hook.url)
    hook.answer = "drop"
    enqueue(service.queue, "one")
    enqueue(service.queue, "two")
    assert service.step()
    lost = next(r for r in service.queue.rows() if r["state"] != "pending")
    assert lost["state"] == "uncertain" and lost["result"] == {"code": "answer_lost"} and len(hook.requests) == 1
    # Ten minutes, then a day: time alone gives no leave to send it again or to start the next.
    real = time.time
    for later in (600, 86400):
        monkeypatch.setattr(time, "time", lambda later=later: real() + later)
        assert service.step() is False
    monkeypatch.undo()
    assert len(hook.requests) == 1
    claim = routine(service).claim(json.loads(hook.requests[0]["body"]))
    routine(service).finish(claim["wake_id"], claim["claim_token"], state="completed", result={"summary": "late"})
    assert service.step() is True
    assert row(service, lost["wake_id"])["state"] == "completed"
    assert len(hook.requests) == 1


@pytest.mark.parametrize("answer", [408, 409, 429, 500, 502, 503, 504])
def test_answers_that_can_come_after_a_round_started_are_uncertain(tmp_path, hook, answer):
    runtime, service = grok(tmp_path, hook.url)
    hook.answer = answer
    enqueue(service.queue, "one")
    enqueue(service.queue, "two")
    assert service.step()
    assert [r["state"] for r in service.queue.rows()].count("uncertain") == 1
    assert service.step() is False and len(hook.requests) == 1


@pytest.mark.parametrize("answer", [301, 400, 401, 403, 404, 422])
def test_a_refusal_starts_nothing_fails_the_wake_and_frees_the_place(tmp_path, hook, answer):
    runtime, service = grok(tmp_path, hook.url)
    hook.answer = answer
    enqueue(service.queue, "one")
    assert service.step()
    refused = row(service)
    assert refused["state"] == "failed" and refused["result"] == {"code": "refused_%d" % answer}
    enqueue(service.queue, "two")
    assert service.step() and len(hook.requests) == 2, "a refused wake holds nothing"


def test_a_host_that_cannot_be_reached_is_asked_again_later_and_at_last_failed(tmp_path, monkeypatch):
    spare = socket.socket()
    spare.bind(("127.0.0.1", 0))
    port = spare.getsockname()[1]
    spare.close()
    runtime, service = grok(tmp_path, "http://127.0.0.1:%d/hook" % port)
    enqueue(service.queue)
    assert service.step()
    assert row(service)["state"] == "pending" and row(service)["attempts"] == 1
    assert service.step() is False, "a pause before the next try"

    # The rest refused at once: a refused connection on Windows takes its two seconds, and the rule is the same.
    def refused(self):
        raise ConnectionRefusedError("refused")
    monkeypatch.setattr("http.client.HTTPConnection.connect", refused)
    for attempt in range(2, NOT_REACHED_TRIES + 1):
        service.hold_until = 0
        assert service.step()
    assert row(service)["state"] == "failed" and row(service)["result"] == {"code": "not_reached"}
    assert row(service)["attempts"] == NOT_REACHED_TRIES


def test_a_webhook_file_that_cannot_be_read_sends_nothing(tmp_path, hook):
    runtime, service = grok(tmp_path, hook.url)
    (tmp_path / "webhook_url").write_text("http://example.com/hook\n", encoding="utf-8")
    enqueue(service.queue)
    assert service.step()
    assert row(service)["state"] == "pending" and hook.requests == []


# ------------------------------------------------------------------------------------- restarts and receipts --

def test_a_crash_after_the_reservation_is_uncertain_and_nothing_is_sent(tmp_path, hook):
    runtime, service = grok(tmp_path, hook.url)
    enqueue(service.queue)
    reserved = service.queue.claim_webhook("grok")
    assert reserved is not None and row(service)["dispatch_phase"] == "reserved"
    WakeQueue(service.queue.path, namespace=runtime.keys.hash).recover()
    assert row(service)["state"] == "uncertain"
    assert service.step() is False and hook.requests == []


def test_a_restart_keeps_a_round_the_host_answered_and_its_receipt_still_ends_it(tmp_path, hook):
    runtime, service = grok(tmp_path, hook.url)
    enqueue(service.queue)
    assert service.step()
    restarted = WakeQueue(service.queue.path, namespace=runtime.keys.hash)
    restarted.recover()
    assert row(service)["state"] == "dispatching" and row(service)["dispatch_phase"] == "submitted"
    claim = routine(service).claim(json.loads(hook.requests[0]["body"]))
    routine(service).finish(claim["wake_id"], claim["claim_token"], state="failed", result={"reason": "post gone"})
    assert service.step() and row(service)["state"] == "failed" and len(hook.requests) == 1


def test_an_expired_authorization_starts_nothing_but_still_reads_receipts(tmp_path, hook):
    runtime, service = grok(tmp_path, hook.url)
    enqueue(service.queue, "one")
    assert service.step()
    service.config["expires_at"] = time.time() - 1
    enqueue(service.queue, "two")
    claim = routine(service).claim(json.loads(hook.requests[0]["body"]))
    routine(service).finish(claim["wake_id"], claim["claim_token"], state="completed", result={})
    assert service.step() is True
    assert service.step() is False and len(hook.requests) == 1
    assert not service.stop.is_set(), "the worker goes on reading receipts"


def test_a_receipt_of_another_body_or_home_is_not_believed(tmp_path, hook):
    runtime, service = grok(tmp_path, hook.url)
    enqueue(service.queue)
    assert service.step()
    active = service.queue.active()
    forged = {"wake_id": active["wire_wake_id"], "payload_sha256": "0" * 64, "state": "completed", "result": {}}
    assert service.queue.reconcile(active, forged) is False
    other = ReceiptStore(service.config["receipts"], home="someone-else", target="grok")
    claim = other.claim(json.loads(hook.requests[0]["body"]))
    other.finish(claim["wake_id"], claim["claim_token"], state="completed", result={})
    assert service.step() is False and row(service)["state"] == "dispatching"


def test_a_round_that_ended_is_not_changed_by_a_late_receipt(tmp_path, hook):
    runtime, service = grok(tmp_path, hook.url)
    hook.answer = 502
    enqueue(service.queue)
    assert service.step()
    service.queue.resolve(row(service)["wake_id"], "failed")
    active = dict(row(service))
    claim = routine(service).claim(json.loads(hook.requests[0]["body"]))
    routine(service).finish(claim["wake_id"], claim["claim_token"], state="completed", result={"late": True})
    receipt = routine(service).status(claim["wake_id"])
    assert service.queue.reconcile(active, receipt) is False
    assert row(service)["state"] == "failed" and row(service)["error"] == "resolved by owner; old worker checked"


def test_the_owner_resolves_a_round_handed_to_the_host_but_not_one_running_here(tmp_path, hook):
    runtime, service = grok(tmp_path, hook.url)
    enqueue(service.queue)
    assert service.step()
    service.queue.resolve(row(service)["wake_id"], "failed")
    assert row(service)["state"] == "failed"
    local = WakeQueue(tmp_path / "local.sqlite3")
    local.prepare("ollama", [poke("three")])
    local.saved("ollama", ["three"])
    request = local.claim("ollama")
    with pytest.raises(ValueError):
        local.resolve(request.wake_id, "failed")


def test_a_poke_through_a_scope_or_door_is_not_handed_over(tmp_path, hook):
    runtime, service = grok(tmp_path, hook.url)
    enqueue(service.queue, "scoped", places=("team",))
    assert service.step() is False and hook.requests == []
    assert row(service)["state"] == "failed" and "scope or a door" in row(service)["error"]
    enqueue(service.queue, "open")
    assert service.step() and json.loads(hook.requests[0]["body"])["post_ids"] == ["open"]


# ------------------------------------------------------------------------------------------- the database --

PILOT = """CREATE TABLE rounds (
    wake_id TEXT PRIMARY KEY, target TEXT NOT NULL, post_id TEXT NOT NULL,
    state TEXT NOT NULL, ready INTEGER NOT NULL DEFAULT 0,
    expires INTEGER NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
    context TEXT NOT NULL, result TEXT, error TEXT,
    UNIQUE(target, post_id))"""


def test_a_database_of_the_pilot_is_migrated_in_place_and_again_without_harm(tmp_path):
    path = tmp_path / "wake.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute(PILOT)
        for wake_id, state, result in (("a" * 64, "completed", '{"output": "kept"}'), ("b" * 64, "uncertain", None), ("c" * 64, "pending", None)):
            db.execute("INSERT INTO rounds (wake_id,target,post_id,state,ready,expires,created,updated,context,result) VALUES(?,?,?,?,1,?,1,1,?,?)",
                       (wake_id, "claude", wake_id[:4], state, int(time.time()) + 600, json.dumps({"pokes": [poke(wake_id[:4])]}), result))
    queue = WakeQueue(path)
    WakeQueue(path)
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA
        columns = {one[1] for one in db.execute("PRAGMA table_info(rounds)")}
    assert {"dispatch_kind", "dispatch_phase", "wire_wake_id", "payload_sha256", "submitted_at", "provider_request_id", "attempts"} <= columns
    kept = {one["wake_id"]: one for one in queue.rows()}
    assert kept["a" * 64]["result"] == {"output": "kept"} and kept["b" * 64]["state"] == "uncertain"
    assert queue.claim("claude") is None, "the pilot's uncertain round still holds the place"


def test_the_pilots_own_checks_still_see_a_round_handed_to_the_host(tmp_path, hook):
    runtime, service = grok(tmp_path, hook.url)
    enqueue(service.queue)
    assert service.step()
    with sqlite3.connect(service.queue.path) as db:
        # What the pilot's queue asks before it claims, and what its recover does: they know two states only.
        assert db.execute("SELECT 1 FROM rounds WHERE state IN ('dispatching','uncertain') LIMIT 1").fetchone()
        db.execute("UPDATE rounds SET state='uncertain',error='owner stopped during model round',updated=? WHERE state='dispatching'", (time.time(),))
    claim = routine(service).claim(json.loads(hook.requests[0]["body"]))
    routine(service).finish(claim["wake_id"], claim["claim_token"], state="completed", result={})
    assert service.step() and row(service)["state"] == "completed"


def test_a_database_of_a_newer_schema_is_left_alone(tmp_path):
    path = tmp_path / "wake.sqlite3"
    WakeQueue(path)
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA user_version=%d" % (SCHEMA + 1))
    with pytest.raises(RuntimeError, match="newer"):
        WakeQueue(path)


# --------------------------------------------------------------------------------- configuration and silence --

def test_configuring_grok_keeps_the_url_and_secret_in_their_files(tmp_path, hook):
    from aamio.wake_cli import run
    runtime = build(str(tmp_path))
    (tmp_path / "url").write_text(hook.url, encoding="utf-8")
    (tmp_path / "secret").write_text(SECRET, encoding="utf-8")
    shown = []
    args = SimpleNamespace(wake_command="configure", target="grok", timeout=None, budget_usd=0.25, until=None,
                           url_file=str(tmp_path / "url"), secret_file=str(tmp_path / "secret"), receipts=str(tmp_path / "receipts.sqlite"))
    run(args, runtime, shown.append)
    saved = configuration(runtime)
    assert saved["target"] == "grok" and saved["timeout"] == 30
    text = json.dumps(saved) + json.dumps(shown)
    assert hook.url not in text and SECRET not in text
    (tmp_path / "url").write_text("http://example.com/hook", encoding="utf-8")
    with pytest.raises(ValueError, match="https"):
        run(args, runtime, shown.append)
    args.url_file, args.receipts = str(tmp_path / "url"), None
    with pytest.raises(ValueError, match="--receipts"):
        run(args, runtime, shown.append)


def test_plain_listening_stays_silent_with_grok_configured(tmp_path, hook):
    from test_pokes import listening, post, sse
    runtime, service = grok(tmp_path, hook.url)
    runtime._save_json("wake.json", service.config)
    stream = sse(("post", {"places": [0], "post": post("p1")}, 1))
    asked, waits = listening(runtime, [(200, stream, {})])
    assert [one["id"] for one in runtime.pokes.live()] == ["p1"]
    assert hook.requests == [] and service.queue.rows() == [], "listening alone reserves no round and sends nothing"
    assert set(method for method, *_ in asked) == {"stream"}

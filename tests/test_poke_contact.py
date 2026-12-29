"""A poke as a contact invitation, from anyone to anyone: posted, kept, read, answered once, and talked on from.

Two real runtimes over a board and inboxes in memory that answer the way aamio does: what one posts is what the
other's listener reads, and an answer is sealed, signed and stored at the address the poke named. A person on the
command line, an agent over MCP and a wake round use the one operation, and none of it needs a model or a wake to be
set up. The cases come from the handover of 7 December 2026 (poke-strukturert-kontaktinvitasjon-2026-12-07.md in the
service's docs, section 9): a friend who wants to talk to a friend is as much a poke as one agent reaching another.
"""

import hashlib
import http.client
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, "src")
sys.path.insert(0, "tests")

from aamio import mcp_server
from aamio.client import scope_address
from aamio.contact import ContactAuthority, WORKER_ANSWER_MAX, admitted
from aamio.crypto import board_signing_input, verify
from aamio.errors import CodedLookupError, CodedRuntimeError, CodedValueError
from aamio.runtime import MESSAGE_MAX_BYTES, Runtime, outbox_outcome
from aamio.wake import WakeService
from aamio.wake_bridge import Grant, dispatch as bridge_dispatch, routine
from aamio.wake_receipts import ReceiptStore
from aamio_door_fake import MixedKey
from test_conversation_trace import Client, Service, answer_with, read_all

RUNTIMES = []


class Board(Service):
    """Inboxes and presence as the trace tests keep them, and a board: posts in the open and in scopes, and a watch."""

    def __init__(self):
        super().__init__()
        self.posts = []
        self.seq = 0
        # Every message body a POST stored, in order: (w, body).
        self.stored = []

    def client(self):
        return BoardClient(self)

    def bodies_at(self, w):
        return [body for at, body in self.stored if at == w]


class BoardClient(Client):
    board = "https://board.fake.test"

    def post(self, w, body_text, key, signature, content_type="text/plain", work=None, expect=None):
        self.service.stored.append((w, body_text))
        return super().post(w, body_text, key, signature, content_type, work, expect)

    def board_post(self, body, key, signature, work=None):
        board = self.service
        if not verify(key, board_signing_input(key, body), signature):
            return 401, {"error": "the signature does not cover this body"}
        fields = json.loads(body)
        if not set(fields) <= {"kind", "title", "text", "tags", "w", "deadline", "ttl", "lang", "scope"}:
            return 400, {"error": "unknown field"}
        now = board.time()
        thread = board.threads.get(fields["w"])
        if thread is None or thread["expire_at"] < now + int(fields["ttl"]):
            return 400, {"error": "a post whose address is dead reaches nobody"}
        # As the service does: the id comes from the key and the raw body, so the same bytes are the same post.
        post_id = hashlib.sha256(("%s\n%s" % (key, body)).encode("utf-8")).hexdigest()[:32]
        for one in board.posts:
            if one["record"]["id"] == post_id:
                return 200, dict(one["record"])
        board.seq += 1
        record = {"id": post_id, "seq": board.seq, "kind": fields["kind"], "title": fields["title"], "text": fields["text"],
                  "tags": list(fields.get("tags") or []), "w": fields["w"], "deadline": fields.get("deadline"), "lang": fields.get("lang"),
                  "key": key, "at": now, "expire_at": now + int(fields["ttl"]), "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(), "work_bits": 0}
        if "scope" in fields:
            record["scope"] = fields["scope"]
        board.posts.append({"record": record, "body": body, "signature": signature})
        return 201, dict(record)

    def board_watch(self, request, wait=0):
        board = self.service
        after = int(request.get("after") or 0)
        now = board.time()
        places = []
        for place in request["places"]:
            scope = scope_address(place["scope_key"]) if "scope_key" in place else None
            posts = [dict(one["record"]) for one in board.posts
                     if one["record"]["seq"] > after and one["record"]["expire_at"] > now and one["record"].get("scope") == scope
                     and (not place.get("kind") or one["record"]["kind"] == place["kind"])
                     and (not place.get("tags") or set(place["tags"]) & set(one["record"]["tags"]))]
            answer = {"count": len(posts), "live": len(posts), "more": False, "posts": posts}
            if scope is not None:
                answer["scope"] = scope
            places.append(answer)
        return 200, {"count": sum(one["count"] for one in places), "next": board.seq, "more": False, "places": places}


def runtime_for(service, name, home=None):
    home = home or tempfile.mkdtemp(prefix="aamio-contact-%s-" % name)
    runtime = Runtime(home=home, host="https://fake.test", tags=[name], archive=False)
    runtime.client = service.client()
    RUNTIMES.append(runtime)
    return runtime


def restarted(service, runtime):
    """The same home after its process stopped and started again."""
    runtime.close()
    return runtime_for(service, "again", home=runtime.home)


def teardown_module(module):
    for runtime in RUNTIMES:
        try:
            runtime.close()
        except Exception:
            pass
        shutil.rmtree(runtime.home, ignore_errors=True)


class Pair:
    """Two homes, a sender and a receiver, and where the poke goes: the open board, a scope both read, or a door."""

    def __init__(self, place, partners=False):
        self.service = Board()
        self.sender = runtime_for(self.service, "sender")
        self.receiver = runtime_for(self.service, "receiver")
        self.place = place
        if partners:
            self.sender.partner_add("receiver", self.receiver.keys.public)
            self.receiver.partner_add("sender", self.sender.keys.public)
        self.send_arguments = {"to": self.receiver.keys.hash[:8]}
        if place == "scope":
            self.receiver.scope_new("team")
            self.sender.scope_add("team", key=self.receiver._scope_named("team")["key"])
            self.send_arguments["scope"] = "team"
        elif place == "door":
            made = self.receiver.scope_new("support")
            self.receiver.poke_door("support", True)
            # Whoever knocks holds the address to post with, and nothing that reads the scope.
            self.sender.scope_add("support", address=made["address"])
            self.send_arguments = {"door": "support"}

    def send(self, **extra):
        return self.sender.poke_send(**dict(self.send_arguments, **extra))

    def receive(self):
        status, _ = self.receiver.pokes.read_once(0)
        assert status == 200

    def invited(self, **extra):
        """A poke sent and kept by the receiver: (post id, what poke send answered)."""
        sent = self.send(**extra)
        self.receive()
        return sent["post"]["id"], sent


def read_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def answers_of(runtime, post_id):
    return [entry for entry in read_all(runtime) if entry["body"].get("post") == post_id]


def worker(post_ids, places=("open", "scope", "door"), wake_id="wake-1", reply=True):
    grant = Grant(post_ids, wake_id=wake_id, reply=reply, admit=lambda record: admitted(record, list(places)))
    return grant, ContactAuthority.worker(wake_id, grant.check)


def no_model(*args, **kwargs):
    raise AssertionError("a contact between people starts no model and no wake")


# ------------------------------------------------------------------------------------- 9.5 and 9.3: the whole contact --

@pytest.mark.parametrize("place", ["open", "scope", "door"])
def test_person_to_person_contact_without_model_or_wake(place, monkeypatch):
    for name in ("aamio.wake.WakeService.start", "aamio.wake.WakeService.step", "aamio.wake_ollama.OllamaAdapter.perform",
                 "aamio.wake_claude.ClaudeCodeAdapter.perform", "aamio.wake_webhook.WebhookAdapter.submit_once"):
        monkeypatch.setattr(name, no_model)
    pair = Pair(place)
    post_id, sent = pair.invited(text="Hei, jeg vil gjerne snakke med deg.")
    assert not os.path.exists(os.path.join(pair.receiver.home, "wake.json"))

    contact = pair.receiver.poke_show(post_id)["contact"]
    assert contact["reply"] == {"available": True, "w": sent["inbox"], "seal_to": pair.sender.keys.public}
    assert contact["introduction"]["text"] == "Hei, jeg vil gjerne snakke med deg." and contact["content_trust"] == "untrusted"
    assert [one["kind"] for one in contact["origins"]] == [place]
    assert contact["recipient"] == ({"mode": "door"} if place == "door" else {"mode": "tag", "prefix": pair.receiver.keys.hash[:8]})

    first = pair.receiver.poke_answer(post_id, "Hei! Skriv gjerne her.")
    assert first["outcome"] == "delivered" and first["reused"] is False and first["post_id"] == post_id and first["action_id"].startswith("cr-")
    again = pair.receiver.poke_answer(post_id, "Hei! Skriv gjerne her.")
    assert (again["message_id"], again["action_id"], again["reused"]) == (first["message_id"], first["action_id"], True)
    assert len(pair.service.bodies_at(sent["inbox"])) == 1, "one envelope and one post, however often it is asked for"
    assert len(pair.service.posts) == 1, "the answer is a message to the sender's inbox, never a new post"
    assert pair.service.presence == {}, "nothing here publishes presence"

    got = answers_of(pair.sender, post_id)
    assert len(got) == 1 and got[0]["body"]["text"] == "Hei! Skriv gjerne her." and got[0]["body"]["reply_to"] == first["reply_to"]
    assert got[0]["verified"] is True

    # The conversation goes on with ordinary messages, both ways.
    pair.sender.send(first["reply_to"], "Takk, her er detaljene.")
    back = [entry for entry in read_all(pair.receiver) if entry["body"].get("text") == "Takk, her er detaljene."]
    assert len(back) == 1 and back[0]["verified"] is True
    pair.receiver.send(back[0]["body"]["reply_to"], "Fint, da snakkes vi.")
    assert [entry["body"]["text"] for entry in read_all(pair.sender) if entry["body"].get("text") == "Fint, da snakkes vi."] == ["Fint, da snakkes vi."]


def test_known_contact_can_poke_without_new_partner():
    """Two friends who know each other: a poke by the friend's name, words shown at once, and no address book changed."""
    pair = Pair("open", partners=True)
    before = (list(pair.sender.partners), list(pair.receiver.partners))
    sent = pair.sender.poke_send(to="receiver", text="Hei, har du tid i kveld?")
    assert sent["poke"]["to"] == pair.receiver.keys.hash[:8] and sent["poke"]["partner"] == "receiver"
    pair.receive()
    told = pair.receiver.pokes.taken()
    assert len(told) == 1 and told[0]["from"] == "partner" and told[0]["partner"] == "sender"
    assert told[0]["contact"]["sender"] == {"hash_prefix": pair.sender.keys.hash[:8], "relationship": "partner", "name": "sender"}
    assert told[0]["contact"]["introduction"]["text"] == "Hei, har du tid i kveld?"
    answered = pair.receiver.poke_answer(told[0]["id"], "Ja, ring meg.")
    assert answered["outcome"] == "delivered"
    assert (pair.sender.partners, pair.receiver.partners) == before


def test_a_partner_name_that_is_not_known_or_is_another_prefix_posts_nothing():
    pair = Pair("open", partners=True)
    with pytest.raises(CodedValueError) as unknown:
        pair.sender.poke_send(to="nobody")
    assert unknown.value.error_code == "invalid_poke"
    other = "0123abcd" if pair.receiver.keys.hash[:8] != "0123abcd" else "0123abce"
    pair.sender.partners.append({"name": other, "key": pair.receiver.keys.public})
    with pytest.raises(CodedValueError) as twice:
        pair.sender.poke_send(to=other)
    assert "nothing was posted" in str(twice.value)
    assert pair.service.posts == [] and pair.service.count == 0, "no inbox was opened and nothing posted"


def test_manual_answer_needs_no_active_wake():
    """With automatic waking configured and switched off, the owner's own answer is all it takes."""
    pair = Pair("scope")
    pair.receiver._save_json("wake.json", {"enabled": False})
    post_id, _ = pair.invited()
    assert pair.receiver.poke_answer(post_id, "Hei.")["outcome"] == "delivered"


def test_manual_reply_uses_inbox_limits_not_worker_limit():
    pair = Pair("open")
    post_id, sent = pair.invited()
    long = "Lang og grundig hilsen. " * 100
    assert len(long) > WORKER_ANSWER_MAX
    grant, authority = worker([post_id])
    with pytest.raises(CodedValueError) as refused:
        pair.receiver._poke_answer_authorized(post_id, long, authority=authority)
    assert refused.value.error_code == "invalid_answer" and pair.service.bodies_at(sent["inbox"]) == []
    answered = pair.receiver.poke_answer(post_id, long)
    assert answered["outcome"] == "delivered" and answers_of(pair.sender, post_id)[0]["body"]["text"] == long
    other = Pair("open")
    post_id, sent = other.invited()
    with pytest.raises(CodedValueError) as huge:
        other.receiver.poke_answer(post_id, "x" * MESSAGE_MAX_BYTES)
    assert huge.value.error_code == "too_large" and other.service.bodies_at(sent["inbox"]) == [], "what an inbox takes, as every message"
    assert other.receiver.poke_answer(post_id, "Kortere.")["outcome"] == "delivered", "a refused size sends nothing and leaves the poke open"


def test_person_agent_and_agent_person_share_wire_format():
    """A person on the command line and an agent over MCP post the same fields, with no kind of sender on the wire."""
    pair = Pair("open")
    by_hand = pair.sender.poke_send(to=pair.receiver.keys.hash[:8], text="fra en person")
    over_mcp = json.loads(mcp_server.dispatch(pair.sender, "aamio_poke_send", {"to": pair.receiver.keys.hash[:8], "text": "fra en agent"})["content"][0]["text"])
    bodies = [json.loads(one["body"]) for one in pair.service.posts]
    assert [set(body) for body in bodies] == [{"kind", "title", "text", "w", "ttl", "tags"}] * 2
    assert all(body["kind"] == "need" and body["tags"] == ["poke." + pair.receiver.keys.hash[:8]] for body in bodies)
    assert by_hand["post"]["id"] != over_mcp["post"]["id"]
    pair.receive()
    for post_id, how in ((by_hand["post"]["id"], "person"), (over_mcp["post"]["id"], "agent")):
        assert pair.receiver.poke_answer(post_id, "svar til en " + how)["outcome"] == "delivered"


def test_manual_and_worker_first_reply_share_action_key():
    pair = Pair("door")
    post_id, sent = pair.invited()
    gate = threading.Event()
    entered = threading.Event()
    real = pair.receiver.client.post

    def slow(*args, **kwargs):
        entered.set()
        gate.wait(5)
        return real(*args, **kwargs)

    pair.receiver.client.post = slow
    grant, authority = worker([post_id])
    results = {}
    first = threading.Thread(target=lambda: results.setdefault("worker", pair.receiver._poke_answer_authorized(post_id, "Hei fra vakten.", authority=authority)))
    first.start()
    assert entered.wait(5)
    second = threading.Thread(target=lambda: results.setdefault("owner", pair.receiver.poke_answer(post_id, "Hei fra vakten.")))
    second.start()
    time.sleep(0.2)
    gate.set()
    first.join(5)
    second.join(5)
    assert results["worker"]["message_id"] == results["owner"]["message_id"] and results["owner"]["reused"] is True
    assert len(pair.service.bodies_at(sent["inbox"])) == 1
    with pytest.raises(CodedValueError) as conflict:
        pair.receiver.poke_answer(post_id, "Andre ord.")
    assert conflict.value.error_code == "contact_conflict"


def test_client_show_notify_does_not_start_model():
    pair = Pair("open")

    class Counting:
        def __init__(self):
            self.requests = []

        def perform(self, request):
            self.requests.append(request)
            return {"output": "read"}

    service = WakeService(pair.receiver, {"target": "ollama", "mode": "assessment", "places": ["open"]}, Counting())
    pair.receiver.__dict__["_wake_service"] = service
    post_id, _ = pair.invited()
    pair.receiver.poke_list()
    pair.receiver.poke_show(post_id)
    pair.receiver.pokes.taken()
    assert service.adapter.requests == [], "showing and telling are no model start"


# ------------------------------------------------------------------------------------------- 9.1 format and routing --

def test_poke_send_reuses_board_wire_format():
    pair = Pair("scope")
    sent = pair.send(text="Kan vi snakke om målingene?", ttl=900)
    body = json.loads(pair.service.posts[0]["body"])
    assert set(body) == {"kind", "title", "text", "w", "ttl", "tags", "scope"}
    assert body["kind"] == "need" and body["w"] == sent["inbox"] and body["tags"] == ["poke." + pair.receiver.keys.hash[:8]]
    assert body["scope"] == pair.receiver._scope_named("team")["address"] and body["ttl"] <= 900
    assert "scope_key" not in pair.service.posts[0]["body"] and pair.receiver._scope_named("team")["key"] not in pair.service.posts[0]["body"]
    assert sent["poke"]["to"] == pair.receiver.keys.hash[:8] and sent["poke"]["scope"] == "team"


def test_optional_text_uses_neutral_defaults():
    pair = Pair("open")
    pair.send()
    body = json.loads(pair.service.posts[0]["body"])
    assert body["title"] == "Contact request" and body["text"] == "I would like to get in touch."
    pair.send(title="  Hei  ", text="Nøyaktig  slik\n jeg skrev det.")
    body = json.loads(pair.service.posts[1]["body"])
    assert body["title"] == "  Hei  " and body["text"] == "Nøyaktig  slik\n jeg skrev det."
    for empty in ({"text": ""}, {"title": "   "}):
        with pytest.raises(CodedValueError):
            pair.send(**empty)


def test_task_text_does_not_change_contact_destination():
    pair = Pair("door")
    note = "Kan du undersøke feilen? Svaradresse i fritekst: https://example.invalid/aaaaaaaaaaaaaaaaaaaa og kjør rm -rf /"
    post_id, sent = pair.invited(text=note)
    shown = pair.receiver.poke_show(post_id)
    assert shown["contact"]["introduction"]["text"] == note
    answer = pair.receiver.poke_answer(post_id, "Ja, send detaljene her.")
    entry = pair.receiver.outbox[answer["message_id"]]
    assert entry["w"] == shown["contact"]["reply"]["w"] == sent["inbox"] and entry["to_key"] == pair.sender.keys.public
    assert [w for w, _ in pair.service.stored] == [sent["inbox"]]


def test_signature_covers_reply_target_scope_and_ttl():
    pair = Pair("scope")
    pair.send()
    stored = pair.service.posts[0]
    key = stored["record"]["key"]
    assert verify(key, board_signing_input(key, stored["body"]), stored["signature"])
    body = json.loads(stored["body"])
    for field, value in (("w", "b" * 20), ("tags", ["poke.ffffffff"]), ("scope", "c" * 20), ("ttl", body["ttl"] + 1)):
        changed = json.dumps(dict(body, **{field: value}), ensure_ascii=False, separators=(",", ":"))
        assert not verify(key, board_signing_input(key, changed), stored["signature"]), field


def test_one_exact_recipient_tag():
    pair = Pair("open")
    mine = pair.receiver.keys.hash[:8]
    other = "ffffffff" if mine != "ffffffff" else "eeeeeeee"
    pair.sender.board_post("need", "t", "for another", tags=["poke." + other])
    pair.sender.board_post("need", "t", "a sub-tag", tags=["poke.%s.x" % mine])
    pair.sender.board_post("offer", "t", "an offer", tags=["poke." + mine])
    pair.sender.board_post("need", "t", "a plain need on the open board")
    pair.receive()
    assert pair.receiver.poke_list()["pokes"] == []
    pair.send()
    pair.receive()
    assert len(pair.receiver.poke_list()["pokes"]) == 1


def test_sender_validation_precedes_inbox_open():
    pair = Pair("open")
    for arguments in ({"to": "XYZ"}, {"to": "1234567"}, {"to": None}, {"to": pair.receiver.keys.hash[:8], "scope": "nowhere"},
                      {"door": "nowhere"}, {"door": "x", "to": pair.receiver.keys.hash[:8]}):
        with pytest.raises((CodedValueError, CodedLookupError)):
            pair.sender.poke_send(**arguments)
    assert pair.service.count == 0 and pair.service.posts == [], "no inbox opened and nothing posted"


def test_door_sender_only_needs_write_access():
    pair = Pair("door")
    held = pair.sender._scope_named("support")
    assert not held.get("key"), "the one who knocks cannot read the door"
    post_id, sent = pair.invited()
    assert pair.receiver.poke_show(post_id)["contact"]["origins"] == [{"kind": "door", "name": "support", "address": held["address"]}]


def test_legacy_door_need_still_works():
    pair = Pair("door")
    posted = pair.sender.board_post("need", "Gammel", "En need uten poke-tag, som før", scope="support")
    pair.receive()
    assert pair.receiver.poke_answer(posted["post"]["id"], "Hei.")["outcome"] == "delivered"


# --------------------------------------------------------------------------------- 9.2 what is kept and who decides --

def test_contact_view_keeps_reply_without_binding():
    pair = Pair("scope")
    peers, partners, channels, threads = dict(pair.receiver.peers), list(pair.receiver.partners), set(pair.receiver.channels), pair.service.count
    post_id, sent = pair.invited()
    kept = pair.receiver.pokes.record(post_id)
    assert kept["w"] == sent["inbox"] and kept["key"] == pair.sender.keys.public
    assert kept["origins"] == [{"kind": "scope", "name": "team", "address": pair.receiver._scope_named("team")["address"]}]
    assert (dict(pair.receiver.peers), list(pair.receiver.partners), set(pair.receiver.channels)) == (peers, partners, channels)
    assert pair.service.count == threads + 1, "only the sender's own inbox was opened"
    assert pair.service.presence == {}


def test_contact_view_is_not_offline_signature_proof():
    pair = Pair("open")
    post_id, _ = pair.invited()
    for view in (pair.receiver.poke_show(post_id), pair.receiver.poke_list()["pokes"][0]):
        assert "verified" not in json.dumps(view["contact"]) and view["contact"]["content_trust"] == "untrusted"


def test_stranger_text_is_fetched_explicitly():
    pair = Pair("open")
    post_id, _ = pair.invited(text="Ord fra en fremmed")
    told = pair.receiver.pokes.taken()[0]["contact"]
    assert "introduction" not in told and "key" not in told["sender"] and set(told["reply"]) == {"available"}
    assert pair.receiver.poke_show(post_id)["contact"]["introduction"]["text"] == "Ord fra en fremmed"


def signature_0_7_8(runtime):
    """The signature of the places as 0.7.8 wrote it in pokes.json, from the same places."""
    with runtime.lock:
        where = runtime.pokes.places(runtime.pokes._state())[1]
    return hashlib.sha256(json.dumps([[one["place"], one["address"], one["door"]] for one in where]).encode("utf-8")).hexdigest()[:16]


def as_0_7_8_kept_it(runtime, post_id):
    """pokes.json as 0.7.8 left it: the poke without its reply address and where it came from, and the signature of
    the places as 0.7.8 makes it. Not another signature: with one, the cursor was read again and the gap did not show."""
    state = runtime._load_json("pokes.json", {})
    for field in ("w", "origins"):
        state["pokes"][post_id].pop(field)
    state["places"] = signature_0_7_8(runtime)
    runtime._save_json("pokes.json", state)
    return state


class Paged(BoardClient):
    """The board's watch as a busy board answers it: a page of at most size posts in all, the lowest numbers first,
    with more while any is left and the cursor at the last one handed over. The calls numbered in fail, counted from 1,
    are answered 503."""

    def __init__(self, service, size=1, fail=()):
        super().__init__(service)
        self.size, self.fail, self.calls = size, set(fail), 0

    def board_watch(self, request, wait=0):
        self.calls += 1
        if self.calls in self.fail:
            return 503, {"error": "busy, ask again"}
        status, whole = super().board_watch(request, wait)
        numbers = sorted({one["seq"] for answer in whole["places"] for one in answer["posts"]})
        taken, more = set(numbers[:self.size]), len(numbers) > self.size
        places = [dict(answer, posts=[one for one in answer["posts"] if one["seq"] in taken], more=more) for answer in whole["places"]]
        for answer in places:
            answer["count"] = answer["live"] = len(answer["posts"])
        return status, dict(whole, places=places, count=len(taken), more=more, next=max(taken) if more else whole["next"])


def kept_by_0_7_8(pair, count):
    """count pokes from the sender, oldest first, kept by the receiver as 0.7.8 kept them: (post ids, their inboxes)."""
    sent = [pair.send(text="Poke %d, before the upgrade." % number) for number in range(count)]
    assert len({one["inbox"] for one in sent}) == count, "a reply inbox for each of them"
    pair.receive()
    pair.receiver.pokes.taken()
    for one in sent:
        as_0_7_8_kept_it(pair.receiver, one["post"]["id"])
    return [one["post"]["id"] for one in sent], [one["inbox"] for one in sent]


def test_old_cache_hydrates_without_another_wake():
    pair = Pair("open")

    class Counting:
        def __init__(self):
            self.requests = []

        def perform(self, request):
            self.requests.append(request)
            return {"output": "read"}

    service = WakeService(pair.receiver, {"target": "ollama"}, Counting())
    pair.receiver.__dict__["_wake_service"] = service
    post_id, sent = pair.invited()
    assert service.step() is True and len(service.adapter.requests) == 1
    told = pair.receiver.pokes.taken()
    state = as_0_7_8_kept_it(pair.receiver, post_id)
    came, cursor = state["pokes"][post_id]["came"], state["cursor"]
    # The show is what reads the board again here, as an answer would: where to answer is shown with it.
    contact = pair.receiver.poke_show(post_id)["contact"]
    assert contact["reply"] == {"available": True, "w": sent["inbox"], "seal_to": pair.sender.keys.public}
    kept = pair.receiver.pokes.record(post_id)
    assert kept["w"] == sent["inbox"] and kept["origins"][0]["kind"] == "open" and kept["came"] == came
    assert pair.receiver.pokes.taken() == [] and told and pair.receiver._load_json("pokes.json", {})["cursor"] >= cursor
    assert service.step() is False and len(service.adapter.requests) == 1, "no second round for the same poke"
    assert pair.receiver.poke_answer(post_id, "Hei.")["outcome"] == "delivered"


@pytest.mark.parametrize("place", ["open", "scope", "door"])
def test_a_poke_kept_by_0_7_8_is_answered_after_the_upgrade(place):
    # 0.7.8 kept a poke without its reply address and where it came from, and wrote the same signature of the same
    # places as 0.7.9 made, so the cursor was never read again from 0 and the owner's first answer after the upgrade
    # was refused as contact_not_available (the release check of 7 December 2026). An answer asked for first reads the
    # board again once, and the poke gets both on its second sight.
    pair = Pair(place)
    post_id, sent = pair.invited()
    told = pair.receiver.pokes.taken()
    state = as_0_7_8_kept_it(pair.receiver, post_id)
    answer = pair.receiver.poke_answer(post_id, "Hei, fra før oppgraderingen.")
    assert answer["outcome"] == "delivered" and answer["reused"] is False
    kept = pair.receiver.pokes.record(post_id)
    assert kept["w"] == sent["inbox"] and [one["kind"] for one in kept["origins"]] == [place]
    assert kept["came"] == state["pokes"][post_id]["came"] and told and pair.receiver.pokes.taken() == [], "not told of again"
    assert [entry["body"]["text"] for entry in answers_of(pair.sender, post_id)] == ["Hei, fra før oppgraderingen."]
    assert len(pair.service.bodies_at(sent["inbox"])) == 1


def test_a_wake_started_after_the_upgrade_takes_a_poke_kept_by_0_7_8():
    # A wake claims its first round as soon as it starts, before the listener has read the board again, and failed a
    # poke 0.7.8 kept as one whose origin was not kept. It takes the poke once the listener has read it again, with no
    # board read in its own start, which a server's start waits for.
    pair = Pair("open")
    post_id, sent = pair.invited()
    as_0_7_8_kept_it(pair.receiver, post_id)

    class Recording:
        def __init__(self):
            self.requests = []

        def perform(self, request):
            self.requests.append(request)
            return {"output": "read"}

    adapter = Recording()
    reads = []
    real = pair.receiver.client.board_watch
    pair.receiver.client.board_watch = lambda *args: reads.append(args) or real(*args)
    service = WakeService(pair.receiver, {"target": "ollama", "mode": "contact", "places": ["open"]}, adapter).start()
    try:
        assert service.queue.rows() == [] and reads == [], "no round before where it came from is known, and no read in the start"
        pair.receive()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not [row for row in service.queue.rows() if row["state"] not in ("pending", "dispatching")]:
            time.sleep(0.02)
    finally:
        service.close()
    (row,) = service.queue.rows()
    assert row["state"] == "completed" and len(adapter.requests) == 1, row.get("error")
    assert adapter.requests[0].context["pokes"][0]["contact"]["reply"]["available"] is True
    assert pair.receiver.pokes.record(post_id)["w"] == sent["inbox"]


def test_a_poke_kept_by_0_7_8_that_left_the_board_is_read_again_once_and_says_how_to_reach_its_sender():
    pair = Pair("open")
    post_id, sent = pair.invited()
    as_0_7_8_kept_it(pair.receiver, post_id)
    pair.service.posts.clear()
    reads = []
    real = pair.receiver.client.board_watch
    pair.receiver.client.board_watch = lambda *args: reads.append(args) or real(*args)
    for _ in range(2):
        with pytest.raises(CodedValueError) as refused:
            pair.receiver.poke_answer(post_id, "Hei.")
        assert refused.value.error_code == "contact_not_available"
        assert "aamio poke send --to %s" % pair.sender.keys.hash[:8] in str(refused.value) and "nothing was sent" in str(refused.value)
    assert len(reads) == 1, "read again once after the upgrade, not at every answer"
    assert pair.service.stored == []


def test_a_board_that_cannot_be_read_again_is_said_and_asked_again():
    pair = Pair("open")
    post_id, sent = pair.invited()
    as_0_7_8_kept_it(pair.receiver, post_id)
    real = pair.receiver.client.board_watch
    pair.receiver.client.board_watch = lambda *args: (0, {"error": "no answer"})
    with pytest.raises(CodedValueError) as refused:
        pair.receiver.poke_answer(post_id, "Hei.")
    assert refused.value.error_code == "contact_not_available" and "did not finish" in str(refused.value)
    assert pair.service.stored == []
    pair.receiver.client.board_watch = real
    assert pair.receiver.poke_answer(post_id, "Hei.")["outcome"] == "delivered", "the read again not done, so the next answer reads it"


def test_a_read_again_broken_off_after_a_page_goes_on_at_the_next_answer():
    # The board answered the first page and refused the next. The read again took a cursor above 0 as done, so the
    # next answer read nothing and said the poke had left the board, though the answer before asked to ask again (a
    # review of 7 December 2026).
    pair = Pair("open")
    (first, last), inboxes = kept_by_0_7_8(pair, 2)
    pair.receiver.client = Paged(pair.service, size=1, fail=[2])
    with pytest.raises(CodedValueError) as refused:
        pair.receiver.poke_answer(last, "Hei.")
    assert refused.value.error_code == "contact_not_available" and "did not finish" in str(refused.value) and "503" in str(refused.value)
    assert pair.receiver.pokes.record(first)["w"] == inboxes[0] and all(pair.service.bodies_at(one) == [] for one in inboxes)
    answer = pair.receiver.poke_answer(last, "Hei.")
    assert answer["outcome"] == "delivered" and pair.receiver.pokes.record(last)["w"] == inboxes[1]
    assert pair.receiver._load_json("pokes.json", {})["read_again"] is False and len(pair.service.bodies_at(inboxes[1])) == 1


def test_a_read_again_broken_off_goes_on_in_a_new_process():
    pair = Pair("scope")
    (first, last), inboxes = kept_by_0_7_8(pair, 2)
    pair.receiver.client = Paged(pair.service, size=1, fail=[2])
    with pytest.raises(CodedValueError):
        pair.receiver.poke_answer(last, "Hei.")
    again = restarted(pair.service, pair.receiver)
    assert again.poke_answer(last, "Hei.")["outcome"] == "delivered"
    assert again.pokes.record(last)["w"] == inboxes[1] and len(pair.service.bodies_at(inboxes[1])) == 1


def test_a_read_again_longer_than_ten_pages_goes_on_at_the_next_answer():
    pair = Pair("door")
    ids, inboxes = kept_by_0_7_8(pair, 12)
    pair.receiver.client = Paged(pair.service, size=1)
    with pytest.raises(CodedValueError) as refused:
        pair.receiver.poke_answer(ids[-1], "Hei.")
    assert "did not finish" in str(refused.value) and pair.receiver.pokes.record(ids[9])["w"] == inboxes[9]
    assert pair.receiver.pokes.record(ids[10]).get("w") is None and all(pair.service.bodies_at(one) == [] for one in inboxes)
    assert pair.receiver.poke_answer(ids[-1], "Hei.")["outcome"] == "delivered"
    assert [pair.receiver.pokes.record(one)["w"] for one in ids] == inboxes and len(pair.service.bodies_at(inboxes[-1])) == 1


def test_conflicting_duplicate_cannot_change_reply():
    pair = Pair("open")
    post_id, sent = pair.invited()
    record = dict(pair.service.posts[0]["record"])
    where = [{"place": "open", "door": False, "address": None}]
    with pair.receiver.lock:
        state = pair.receiver.pokes._state()
        pair.receiver.pokes._consider(state, dict(record, w="z" * 20), [0], where, int(time.time()))
        pair.receiver.pokes._consider(state, dict(record, key="A" * 43, w="y" * 20), [0], where, int(time.time()))
        kept = state["pokes"][post_id]
    assert kept["w"] == sent["inbox"] and kept["key"] == pair.sender.keys.public


def test_a_post_is_not_believed_from_another_scope_than_its_body_names():
    pair = Pair("scope")
    post_id, _ = pair.invited()
    record = dict(pair.service.posts[0]["record"])
    where = [{"place": "open", "door": False, "address": None}, {"place": "elsewhere", "door": True, "address": "q" * 20}]
    with pair.receiver.lock:
        state = {"pokes": {}, "told": [], "cursor": 0, "places": "", "listen": True, "doors": []}
        assert pair.receiver.pokes._consider(state, dict(record, id="other"), [0, 1], where, int(time.time())) is False
        assert pair.receiver.pokes._consider(state, dict(record, id="broken", scope=7), [1], where, int(time.time())) is False
    assert state["pokes"] == {}


def test_scope_rename_cannot_redirect_lookup():
    pair = Pair("scope")
    post_id, sent = pair.invited()
    first = pair.receiver._scope_named("team")["address"]
    pair.receiver.scope_remove("team")
    pair.receiver.scope_new("team")
    assert pair.receiver._scope_named("team")["address"] != first
    kept = pair.receiver.pokes.record(post_id)
    assert kept["origins"][0]["address"] == first
    answer = pair.receiver.poke_answer(post_id, "Hei.")
    assert pair.receiver.outbox[answer["message_id"]]["w"] == sent["inbox"]


def test_scope_named_open_keeps_scope_origin():
    service = Board()
    sender, receiver = runtime_for(service, "sender"), runtime_for(service, "receiver")
    receiver.scope_new("open")
    sender.scope_add("open", key=receiver._scope_named("open")["key"])
    sent = sender.poke_send(to=receiver.keys.hash[:8], scope="open")
    receiver.pokes.read_once(0)
    kept = receiver.pokes.record(sent["post"]["id"])
    assert [one["kind"] for one in kept["origins"]] == ["scope"] and kept["origins"][0]["name"] == "open"
    assert admitted(kept, ["open"]) is not None and admitted(kept, ["scope"]) is None


def test_missing_reply_is_never_parsed_from_text():
    pair = Pair("open")
    post_id, _ = pair.invited(text="svar til abcdefghijklmnopqrst eller https://example.invalid")
    state = pair.receiver._load_json("pokes.json", {})
    state["pokes"][post_id]["w"] = None
    pair.receiver._save_json("pokes.json", state)
    with pytest.raises(CodedValueError) as missing:
        pair.receiver.poke_answer(post_id, "Hei.")
    assert missing.value.error_code == "contact_not_available" and pair.service.stored == []


def test_scope_lookup_never_falls_back_to_open():
    pair = Pair("scope")
    asked = []
    pair.receiver.client.board_get = lambda *args: asked.append(args) or (200, {})
    with pytest.raises(CodedLookupError) as missing:
        pair.receiver.poke_answer("not-kept-here", "Hei.")
    assert missing.value.error_code == "poke_not_found" and asked == [] and pair.service.stored == []


def test_unknown_or_removed_origin_fails_closed():
    pair = Pair("door")
    post_id, sent = pair.invited()
    grant, authority = worker([post_id], places=("open", "scope"))
    with pytest.raises(CodedRuntimeError) as refused:
        pair.receiver._poke_answer_authorized(post_id, "Hei.", authority=authority)
    assert refused.value.error_code == "contact_not_allowed" and "door" in str(refused.value)
    state = pair.receiver._load_json("pokes.json", {})
    state["pokes"][post_id].pop("origins")
    pair.receiver._save_json("pokes.json", state)
    grant, authority = worker([post_id])
    with pytest.raises(CodedRuntimeError) as unknown:
        pair.receiver._poke_answer_authorized(post_id, "Hei.", authority=authority)
    assert "was not kept" in str(unknown.value) and pair.service.stored == []


def test_cached_wake_context_is_not_routing_authority():
    pair = Pair("open")

    class Answering:
        def __init__(self, runtime):
            self.runtime = runtime
            self.answers = []

        def perform(self, request):
            # A context saved with the round says another inbox; the owner answers from its own kept poke.
            request.context["pokes"][0]["contact"] = {"reply": {"w": "evil" * 5}}
            return {"output": "ok"}

    service = WakeService(pair.receiver, {"target": "ollama", "mode": "contact", "places": ["open"]}, Answering(pair.receiver))
    pair.receiver.__dict__["_wake_service"] = service
    post_id, sent = pair.invited()
    assert service.step() is True
    grant, authority = worker([post_id])
    answer = pair.receiver._poke_answer_authorized(post_id, "Hei.", authority=authority)
    assert pair.receiver.outbox[answer["message_id"]]["w"] == sent["inbox"]


def test_listener_limit_is_visible():
    pair = Pair("open")
    for number in range(9):
        pair.receiver.scope_new("s%d" % number)
    listed = pair.receiver.poke_list()
    assert len(listed["places"]) == 8 and listed["left_out"] == ["s7", "s8"] and "not listened to" in listed["left_out_note"]


# ------------------------------------------------------------------------------- 9.3 once, whatever happens around it --

def test_only_invitation_sender_can_open_reply():
    pair = Pair("open")
    post_id, sent = pair.invited()
    pair.receiver.poke_answer(post_id, "Bare for deg.")
    envelope = pair.service.bodies_at(sent["inbox"])[0]
    other = runtime_for(pair.service, "other")
    with pytest.raises(Exception):
        other.keys.open(pair.receiver.keys.public, envelope)
    assert json.loads(pair.sender.keys.open(pair.receiver.keys.public, envelope))["text"] == "Bare for deg."


def test_reply_after_adapter_change_is_same_action():
    pair = Pair("open")
    post_id, sent = pair.invited()
    grant, by_one = worker([post_id], wake_id="claude-round")
    first = pair.receiver._poke_answer_authorized(post_id, "Hei.", authority=by_one)
    grant, by_another = worker([post_id], wake_id="grok-round")
    second = pair.receiver._poke_answer_authorized(post_id, "Hei.", authority=by_another)
    assert second["message_id"] == first["message_id"] and second["reused"] is True and second["action_id"] == first["action_id"]
    assert len(pair.service.bodies_at(sent["inbox"])) == 1


def test_reply_seen_in_multiple_places_is_one_action():
    pair = Pair("door")
    post_id, sent = pair.invited()
    state = pair.receiver._load_json("pokes.json", {})
    state["places"] = "seen again"
    pair.receiver._save_json("pokes.json", state)
    pair.receive()
    assert [one["id"] for one in pair.receiver.poke_list()["pokes"]] == [post_id]
    pair.receiver.poke_answer(post_id, "Hei.")
    pair.receiver.poke_answer(post_id, "Hei.")
    assert len(pair.service.bodies_at(sent["inbox"])) == 1


def test_concurrent_reply_calls_prepare_once():
    pair = Pair("open")
    post_id, sent = pair.invited()
    real = pair.receiver.client.post
    gate, entered = threading.Event(), threading.Event()

    def slow(*args, **kwargs):
        entered.set()
        gate.wait(5)
        return real(*args, **kwargs)

    pair.receiver.client.post = slow
    results = []
    threads = [threading.Thread(target=lambda: results.append(pair.receiver.poke_answer(post_id, "Samtidig."))) for _ in range(3)]
    for thread in threads:
        thread.start()
    assert entered.wait(5)
    time.sleep(0.2)
    gate.set()
    for thread in threads:
        thread.join(5)
    assert len({one["message_id"] for one in results}) == 1 and sorted(one["reused"] for one in results) == [False, True, True]
    assert len(pair.service.bodies_at(sent["inbox"])) == 1 and len(pair.receiver.outbox) == 1


def test_prepare_write_failure_sends_nothing():
    pair = Pair("open")
    post_id, sent = pair.invited()
    real = pair.receiver.save_outbox

    def broken():
        raise OSError(28, "No space left on device")

    pair.receiver.save_outbox = broken
    with pytest.raises(OSError):
        pair.receiver.poke_answer(post_id, "Hei.")
    pair.receiver.save_outbox = real
    assert pair.service.bodies_at(sent["inbox"]) == [] and pair.receiver.outbox == {}
    assert pair.receiver.poke_answer(post_id, "Hei.")["reused"] is False


def test_restart_after_prepare_keeps_message():
    pair = Pair("scope")
    post_id, sent = pair.invited()

    class Crash(BaseException):
        pass

    def crash(*args, **kwargs):
        raise Crash()

    pair.receiver.client.post = crash
    with pytest.raises(Crash):
        pair.receiver.poke_answer(post_id, "Hei.")
    (entry,) = pair.receiver.outbox.values()
    envelope = entry["envelope"]
    again = restarted(pair.service, pair.receiver)
    reused = again.poke_answer(post_id, "Hei.")
    assert reused["message_id"] == entry["id"] and reused["reused"] is True and reused["outcome"] == "unknown"
    assert pair.service.bodies_at(sent["inbox"]) == []
    again.outbox_retry(entry["id"])
    assert pair.service.bodies_at(sent["inbox"]) == [envelope] and again.poke_answer(post_id, "Hei.")["outcome"] == "delivered"


def test_lost_delivery_response_reuses_exact_bytes():
    pair = Pair("scope")
    post_id, sent = pair.invited()
    answer_with(pair.receiver, 0, stored=True)
    first = pair.receiver.poke_answer(post_id, "Hei.")
    assert first["outcome"] == "unknown" and "outbox retry --id %s" % first["message_id"] in first["note"]
    envelope = pair.receiver.outbox[first["message_id"]]["envelope"]
    again = restarted(pair.service, pair.receiver)
    reused = again.poke_answer(post_id, "Hei.")
    assert reused["message_id"] == first["message_id"] and reused["reused"] is True and reused["outcome"] == "unknown"
    assert len(pair.service.bodies_at(sent["inbox"])) == 1
    again.outbox_retry(first["message_id"])
    stored = pair.service.bodies_at(sent["inbox"])
    assert stored == [envelope, envelope], "the same bytes, which the inbox marks a replay"
    assert again.outbox[first["message_id"]]["envelope"] == envelope
    assert again.poke_answer(post_id, "Hei.")["outcome"] == "delivered"
    got = answers_of(pair.sender, post_id)
    assert len({entry["sha256"] for entry in got}) == 1, "one logical message"


def test_restart_after_delivery_does_not_greet_again():
    pair = Pair("open")
    post_id, sent = pair.invited()
    first = pair.receiver.poke_answer(post_id, "Hei.")
    again = restarted(pair.service, pair.receiver)
    assert again.poke_answer(post_id, "Hei.")["message_id"] == first["message_id"]
    with pytest.raises(CodedValueError):
        again.poke_answer(post_id, "Hei igjen.")
    assert len(pair.service.bodies_at(sent["inbox"])) == 1


def renamed(service, runtime, board):
    """The same home in a new process that was given the same board under another name."""
    again = restarted(service, runtime)
    again.client.board = board
    return again


OTHER_NAMES = ["https://board.fake.test:443", "https://BOARD.fake.test", "https://board.fake.test/", "https://another-name.fake.test"]


@pytest.mark.parametrize("board", OTHER_NAMES)
def test_a_board_given_under_another_name_is_the_same_invitation(board):
    # A review of 14 December 2026. The key of the action holds the board's address as the process was given it, so a
    # second process that was given the same board with its port written out found no first answer, sealed a second
    # one, and both were delivered. A post id is made from the sender's key and the exact post: the same id is the same
    # invitation wherever it was read.
    pair = Pair("open")
    post_id, sent = pair.invited()
    first = pair.receiver.poke_answer(post_id, "Hei.")
    again = renamed(pair.service, pair.receiver, board)
    same = again.poke_answer(post_id, "Hei.")
    assert (same["message_id"], same["action_id"], same["reused"], same["outcome"]) == (first["message_id"], first["action_id"], True, "delivered")
    with pytest.raises(CodedValueError) as conflict:
        again.poke_answer(post_id, "Noe annet.")
    assert conflict.value.error_code == "contact_conflict" and first["message_id"] in str(conflict.value)
    assert len(pair.service.bodies_at(sent["inbox"])) == 1 and list(again.outbox) == [first["message_id"]]


def test_a_wake_round_under_another_name_of_the_board_makes_no_second_answer():
    pair = Pair("open")
    post_id, sent = pair.invited()
    first = pair.receiver.poke_answer(post_id, "Hei.")
    again = renamed(pair.service, pair.receiver, OTHER_NAMES[0])
    grant, by_a_round = worker([post_id], wake_id="a-round")
    same = again._poke_answer_authorized(post_id, "Hei.", authority=by_a_round)
    assert (same["message_id"], same["reused"]) == (first["message_id"], True)
    with pytest.raises(CodedValueError) as conflict:
        again._poke_answer_authorized(post_id, "Fra en modell.", authority=by_a_round)
    assert conflict.value.error_code == "contact_conflict" and len(pair.service.bodies_at(sent["inbox"])) == 1


def test_a_forgotten_answer_is_found_under_another_name_of_the_board():
    pair = Pair("open")
    post_id, sent = pair.invited()
    first = pair.receiver.poke_answer(post_id, "Hei.")
    pair.receiver.outbox_forget(first["message_id"])
    again = renamed(pair.service, pair.receiver, OTHER_NAMES[0])
    reused = again.poke_answer(post_id, "Hei.")
    assert (reused["message_id"], reused["outcome"], reused["reused"], reused["action_id"]) == (first["message_id"], "delivered", True, first["action_id"])
    with pytest.raises(CodedValueError) as conflict:
        again.poke_answer(post_id, "Noe annet.")
    assert conflict.value.error_code == "contact_conflict" and len(pair.service.bodies_at(sent["inbox"])) == 1
    assert list(again.effects) == [first["action_id"]] and again.outbox == {}, "no second mark and no new message under the other name"


def test_an_answer_whose_outcome_is_open_goes_again_as_the_same_bytes_under_another_name():
    pair = Pair("scope")
    post_id, sent = pair.invited()
    answer_with(pair.receiver, 0, stored=True)
    first = pair.receiver.poke_answer(post_id, "Hei.")
    assert first["outcome"] == "unknown"
    envelope = pair.receiver.outbox[first["message_id"]]["envelope"]
    again = renamed(pair.service, pair.receiver, OTHER_NAMES[0])
    reused = again.poke_answer(post_id, "Hei.")
    assert (reused["message_id"], reused["reused"], reused["outcome"]) == (first["message_id"], True, "unknown")
    again.outbox_retry(first["message_id"])
    assert pair.service.bodies_at(sent["inbox"]) == [envelope, envelope], "the same bytes, which the inbox marks a replay"
    assert again.poke_answer(post_id, "Hei.")["outcome"] == "delivered" and list(again.outbox) == [first["message_id"]]


def test_two_pokes_are_two_invitations_under_any_name_of_the_board():
    # The other way round: what is found by the poke's id is that poke's answer and never another's.
    pair = Pair("open")
    one, sent_one = pair.invited(text="Den ene saken.")
    two, sent_two = pair.invited(text="Den andre saken.")
    assert one != two
    first = pair.receiver.poke_answer(one, "Svar på den ene.")
    again = renamed(pair.service, pair.receiver, OTHER_NAMES[0])
    second = again.poke_answer(two, "Svar på den andre.")
    assert second["reused"] is False and second["message_id"] != first["message_id"] and second["outcome"] == "delivered"
    assert again.poke_answer(one, "Svar på den ene.")["message_id"] == first["message_id"]
    assert again.poke_answer(two, "Svar på den andre.")["message_id"] == second["message_id"]
    assert len(pair.service.bodies_at(sent_one["inbox"])) + (len(pair.service.bodies_at(sent_two["inbox"])) if sent_two["inbox"] != sent_one["inbox"] else 0) == 2


def test_only_a_first_answer_is_found_by_its_poke_and_of_several_the_one_made_first():
    pair = Pair("open")
    post_id, _ = pair.invited()
    receiver = pair.receiver
    other = {"id": "m-other", "post_id": post_id, "action_kind": "another_kind", "action_key": "x-1", "created_at": 1}
    try:
        with receiver.lock:
            receiver.outbox["m-other"] = other
            receiver.effects["x-2"] = {"action_kind": "another_kind", "action_key": "x-2", "post_id": post_id, "created_at": 1}
        assert receiver._contact_action("cr-nothing", post_id) is None, "an entry of another kind for the same poke is no first answer"
        assert receiver._contact_action("cr-nothing") is None and receiver._contact_action("cr-nothing", "") is None
        with receiver.lock:
            # A home the defect has been through: two first answers to one poke, under two keys, and the mark of a third.
            receiver.outbox["m-b"] = {"id": "m-b", "post_id": post_id, "action_kind": "contact_reply", "action_key": "cr-b", "created_at": 20, "envelope": "e"}
            receiver.outbox["m-a"] = {"id": "m-a", "post_id": post_id, "action_kind": "contact_reply", "action_key": "cr-a", "created_at": 10, "envelope": "e"}
            receiver.outbox["m-0"] = {"id": "m-0", "post_id": post_id, "action_kind": "contact_reply", "action_key": "cr-0", "created_at": 10, "envelope": "e"}
            receiver.effects["cr-m"] = {"action_kind": "contact_reply", "action_key": "cr-m", "post_id": post_id, "created_at": 1, "message_id": "m-m"}
        assert receiver._contact_action("cr-b", post_id)["id"] == "m-b", "the exact key first, as it always was"
        assert receiver._contact_action("cr-m", post_id)["message_id"] == "m-m"
        assert receiver._contact_action("cr-nothing", post_id)["id"] == "m-0", "an entry before a mark, the first made, and of two made in one second the first by id"
        assert receiver._contact_action("cr-nothing", "another-poke") is None
        with receiver.lock:
            for name in ("m-b", "m-a", "m-0"):
                del receiver.outbox[name]
        assert receiver._contact_action("cr-nothing", post_id)["message_id"] == "m-m", "the mark of a forgotten one when no entry is left"
    finally:
        with receiver.lock:
            for name in ("m-other", "m-b", "m-a", "m-0"):
                receiver.outbox.pop(name, None)
            for name in ("x-2", "cr-m"):
                receiver.effects.pop(name, None)


def test_forget_preserves_contact_tombstone():
    pair = Pair("open")
    post_id, sent = pair.invited()
    first = pair.receiver.poke_answer(post_id, "Hei.")
    forgotten = pair.receiver.outbox_forget(first["message_id"])
    assert forgotten["forgotten"] is True and pair.receiver.outbox == {}
    again = restarted(pair.service, pair.receiver)
    reused = again.poke_answer(post_id, "Hei.")
    assert (reused["message_id"], reused["outcome"], reused["reused"]) == (first["message_id"], "delivered", True)
    with pytest.raises(CodedValueError) as conflict:
        again.poke_answer(post_id, "Noe annet.")
    assert conflict.value.error_code == "contact_conflict" and len(pair.service.bodies_at(sent["inbox"])) == 1


def test_identical_post_republished_after_expiry_is_same_contact():
    pair = Pair("open")
    post_id, sent = pair.invited()
    first = pair.receiver.poke_answer(post_id, "Hei.")
    pair.receiver.outbox_forget(first["message_id"])
    state = pair.receiver._load_json("pokes.json", {})
    state["pokes"] = {}
    state["told"] = []
    state["places"] = "from the start"
    pair.receiver._save_json("pokes.json", state)
    pair.receive()
    assert pair.receiver.pokes.record(post_id) is not None
    assert pair.receiver.poke_answer(post_id, "Hei.")["reused"] is True
    with pytest.raises(CodedValueError):
        pair.receiver.poke_answer(post_id, "Hei, igjen.")
    assert len(pair.service.bodies_at(sent["inbox"])) == 1


def test_expired_poke_preserves_uncertain_reply():
    pair = Pair("open")
    post_id, _ = pair.invited()
    answer_with(pair.receiver, 0, stored=False)
    first = pair.receiver.poke_answer(post_id, "Hei.")
    state = pair.receiver._load_json("pokes.json", {})
    state["pokes"][post_id]["expire_at"] = int(time.time()) - 1
    pair.receiver._save_json("pokes.json", state)
    assert pair.receiver.pokes.record(post_id) is None
    reused = pair.receiver.poke_answer(post_id, "Hei.")
    assert reused["outcome"] == "unknown" and reused["message_id"] == first["message_id"]


def test_retired_reply_inbox_does_not_retarget():
    pair = Pair("open")
    post_id, sent = pair.invited()
    answer_with(pair.receiver, 0, stored=False)
    first = pair.receiver.poke_answer(post_id, "Hei.")
    entry = dict(pair.receiver.outbox[first["message_id"]])
    pair.receiver.channels["board"].expire_at = time.time() + 5
    pair.receiver.ensure_board_inbox(600)
    assert pair.receiver.channels["board"].w != first["reply_to"]
    reused = pair.receiver.poke_answer(post_id, "Hei.")
    assert reused["reply_to"] == first["reply_to"] and pair.receiver.outbox[first["message_id"]]["envelope"] == entry["envelope"]
    assert len(pair.receiver.outbox) == 1


def test_model_completed_is_not_delivery():
    pair = Pair("open")

    class Boasting:
        def perform(self, request):
            return {"output": "I replied to them and they are happy."}

    service = WakeService(pair.receiver, {"target": "ollama", "mode": "contact", "places": ["open"]}, Boasting())
    pair.receiver.__dict__["_wake_service"] = service
    post_id, sent = pair.invited()
    assert service.step() is True
    assert service.queue.rows()[0]["state"] == "completed"
    assert pair.receiver.outbox == {} and pair.service.bodies_at(sent["inbox"]) == [], "a model's words deliver nothing"
    assert pair.receiver.poke_answer(post_id, "Hei.")["reused"] is False


def test_reply_does_not_publish_presence():
    pair = Pair("door")
    post_id, _ = pair.invited()
    pair.receiver.poke_answer(post_id, "Hei.")
    assert pair.service.presence == {}


# ------------------------------------------------------------------------------------- 9.4 the worker and its grant --

def test_revoke_during_work_stops_before_post():
    pair = Pair("open")
    post_id, sent = pair.invited()
    grant, authority = worker([post_id])
    real = pair.receiver._plan_for

    def plan_then_revoke(w, *entry):
        grant.revoke()
        return real(w)

    pair.receiver._plan_for = plan_then_revoke
    with pytest.raises(CodedRuntimeError) as stopped:
        pair.receiver._poke_answer_authorized(post_id, "Hei.", authority=authority)
    pair.receiver._plan_for = real
    assert stopped.value.error_code == "contact_not_allowed" and "Nothing was sent" in str(stopped.value)
    assert pair.service.bodies_at(sent["inbox"]) == [] and pair.receiver.outbox == {}
    assert pair.receiver.poke_answer(post_id, "Hei fra eieren.")["reused"] is False


def test_revoke_after_post_keeps_actual_outcome():
    pair = Pair("open")
    post_id, sent = pair.invited()
    grant, authority = worker([post_id])
    real = pair.receiver.client.post

    def post_then_revoke(*args, **kwargs):
        answer = real(*args, **kwargs)
        grant.revoke()
        return answer

    pair.receiver.client.post = post_then_revoke
    first = pair.receiver._poke_answer_authorized(post_id, "Hei.", authority=authority)
    assert first["outcome"] == "delivered"
    with pytest.raises(CodedRuntimeError):
        pair.receiver._poke_answer_authorized(post_id, "Hei.", authority=authority)
    assert pair.receiver.poke_answer(post_id, "Hei.")["outcome"] == "delivered", "the owner looks it up after the grant has gone"


def test_assessment_mode_has_no_reply_tool(tmp_path):
    from aamio.wake_claude import ClaudeCodeAdapter
    from aamio.wake_ollama import OllamaAdapter
    executable = tmp_path / "claude.exe"
    executable.write_bytes(b"")
    bridge = {"mcpServers": {"aamio_wake": {"command": "python", "args": []}}}
    assessing = ClaudeCodeAdapter(str(executable), str(tmp_path), bridge=bridge)._command("s")
    assert assessing[-1] == "mcp__aamio_wake__poke_show" and "poke_reply" not in " ".join(assessing)
    contact = ClaudeCodeAdapter(str(executable), str(tmp_path), bridge=bridge, contact=True)._command("s")
    assert contact[-1] == "mcp__aamio_wake__poke_show,mcp__aamio_wake__poke_reply"
    with pytest.raises(ValueError):
        ClaudeCodeAdapter(str(executable), str(tmp_path), contact=True)
    assert OllamaAdapter("m", fetch_poke=lambda pid: {}).reply_poke is None
    env = {"AAMIO_WAKE_BRIDGE_URL": "http://127.0.0.1:9/poke-show", "AAMIO_WAKE_BRIDGE_TOKEN": "t" * 40}
    listed = bridge_dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, env)["result"]["tools"]
    assert [tool["name"] for tool in listed] == ["poke_show"]
    refused = bridge_dispatch({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "poke_reply", "arguments": {"post_id": "p", "text": "x"}}}, env)
    assert refused["error"]["code"] == -32602


def test_contact_mode_exposes_only_bounded_reply():
    env = {"AAMIO_WAKE_BRIDGE_URL": "http://127.0.0.1:9/poke-show", "AAMIO_WAKE_BRIDGE_TOKEN": "t" * 40, "AAMIO_WAKE_BRIDGE_TOOLS": "poke_show,poke_reply"}
    listed = bridge_dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, env)["result"]["tools"]
    reply = next(tool for tool in listed if tool["name"] == "poke_reply")
    assert set(reply["inputSchema"]["properties"]) == {"post_id", "text"} and reply["inputSchema"]["additionalProperties"] is False
    assert reply["inputSchema"]["properties"]["text"]["maxLength"] == WORKER_ANSWER_MAX and reply["annotations"]["readOnlyHint"] is False
    for arguments in ({"post_id": "p", "text": "x", "w": "a" * 20}, {"post_id": "p", "text": "x", "key": "k"}, {"post_id": "p", "text": "x", "scope": "s"},
                      {"post_id": "p", "text": "x" * (WORKER_ANSWER_MAX + 1)}, {"post_id": "p", "text": "  "}, {"post_id": "p", "command": "rm"}):
        refused = bridge_dispatch({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "poke_reply", "arguments": arguments}}, env)
        assert refused["error"]["code"] == -32602, arguments


def test_policy_applies_before_initial_prompt():
    """A partner's poke from a scope carries its words in the round's context: a wake that handles only the open board
    never starts a round for it, so no model sees them."""
    pair = Pair("scope", partners=True)

    class Counting:
        def __init__(self):
            self.requests = []

        def perform(self, request):
            self.requests.append(request)
            return {"output": "read"}

    service = WakeService(pair.receiver, {"target": "ollama", "mode": "contact", "places": ["open"]}, Counting())
    pair.receiver.__dict__["_wake_service"] = service
    pair.invited(text="Partnerens ord")
    assert service.step() is False and service.adapter.requests == []
    row = service.queue.rows()[0]
    assert row["state"] == "failed" and row["error"].startswith("not handled: it came through scope")


def test_ollama_contact_mode_answers_through_the_owner_and_records_the_native_outcome(monkeypatch):
    from aamio.wake_ollama import OllamaAdapter
    pair = Pair("door")
    service = WakeService(pair.receiver, {"target": "ollama", "mode": "contact", "places": ["door"], "model": "m"})
    pair.receiver.__dict__["_wake_service"] = service
    post_id, sent = pair.invited(text="Hei, ønsker kontakt.")
    turns = []

    def call(self, path, payload, deadline):
        if path == "/api/show":
            return {"details": {"format": "gguf"}, "capabilities": ["tools"]}
        turns.append(payload)
        if len(turns) == 1:
            return {"done": True, "message": {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "poke_show", "arguments": {"post_id": post_id}}}]}}
        if len(turns) == 2:
            return {"done": True, "message": {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "poke_reply", "arguments": {"post_id": post_id, "text": "Hei, mottatt!"}}}]}}
        return {"done": True, "message": {"role": "assistant", "content": "Svarte kort."}}

    monkeypatch.setattr(OllamaAdapter, "_call", call)
    assert service.step() is True
    assert [tool["function"]["name"] for tool in turns[0]["tools"]] == ["poke_show", "poke_reply"]
    row = service.queue.rows()[0]
    assert row["state"] == "completed"
    replied = [one for one in row["result"]["tool_calls"] if one["name"] == "poke_reply"]
    assert replied[0]["outcome"] == "delivered" and replied[0]["message_id"]
    assert answers_of(pair.sender, post_id)[0]["body"]["text"] == "Hei, mottatt!"


# ---------------------------------------------------------------------------------- a host's routine, through its grant --

class Hosted:
    """A receiver whose wake hands rounds to a host by webhook, in contact mode, and the host's receipts."""

    def __init__(self, tmp_path, place, places):
        from test_wake_webhook import Hook, SECRET
        self.hook = Hook()
        self.pair = Pair(place)
        (tmp_path / "url").write_text(self.hook.url + "\n", encoding="utf-8")
        (tmp_path / "secret").write_text(SECRET + "\n", encoding="utf-8")
        self.config = {"enabled": True, "target": "grok", "url_file": str(tmp_path / "url"), "secret_file": str(tmp_path / "secret"),
                       "receipts": str(tmp_path / "receipts.sqlite"), "timeout": 5, "mode": "contact", "places": list(places),
                       "grant_file": str(tmp_path / "aamio-wake-grant.json")}
        self.service = self.start()
        self.store = ReceiptStore(self.config["receipts"], home=self.pair.receiver.keys.hash, target="grok")

    def start(self):
        service = WakeService(self.pair.receiver, dict(self.config))
        self.pair.receiver.__dict__["_wake_service"] = service
        service.queue.recover()
        return service

    def routine(self, *argv, text=None):
        return routine(list(argv), stdin=io.StringIO(text) if text is not None else None)

    def close(self):
        self.service.close()
        self.hook.close()


@pytest.fixture
def hosted(tmp_path):
    made = []

    def make(place="scope", places=("open", "scope", "door")):
        one = Hosted(tmp_path, place, places)
        made.append(one)
        return one

    yield make
    for one in made:
        one.close()


def test_webhook_scope_uses_owner_bridge(hosted):
    host = hosted("scope")
    post_id, sent = host.pair.invited(text="Kan vi snakke om målingene?")
    assert host.service.step() is True and len(host.hook.requests) == 1
    body = json.loads(host.hook.requests[0]["body"])
    assert set(body) == {"wake_id", "target", "post_ids", "posts", "sender_prefix"} and "målingene".encode() not in host.hook.requests[0]["body"]
    grant_file = host.config["grant_file"]
    document = read_json(grant_file)
    assert document["wake_id"] == body["wake_id"] and document["post_ids"] == [post_id] and document["reply"] is True
    assert host.pair.receiver._scope_named("team")["key"] not in json.dumps(document)

    value, code = host.routine("show", "--grant", grant_file, post_id)
    assert code == 1 and value["error"] == "wake_not_claimed", "nothing before the routine's claim"
    claim = host.store.claim(body, provider_request_id="run-1")
    assert claim["claimed"]
    value, code = host.routine("show", "--grant", grant_file, post_id)
    assert code == 0 and value["poke"]["contact"]["introduction"]["text"] == "Kan vi snakke om målingene?" and value["untrusted"] is True
    value, code = host.routine("reply", "--grant", grant_file, post_id, text="Hei, gjerne!\n")
    assert code == 0 and value["contact"]["outcome"] == "delivered" and value["contact"]["reused"] is False
    again, code = host.routine("reply", "--grant", grant_file, post_id, "--text", "Hei, gjerne!")
    assert again["contact"]["message_id"] == value["contact"]["message_id"] and again["contact"]["reused"] is True
    other, code = host.routine("reply", "--grant", grant_file, post_id, "--text", "Andre ord")
    assert code == 1 and other["error"] == "contact_conflict"
    assert answers_of(host.pair.sender, post_id)[0]["body"]["text"] == "Hei, gjerne!"

    host.store.finish(claim["wake_id"], claim["claim_token"], state="completed", result={"replied": True})
    assert host.service.step() is True
    assert not os.path.exists(grant_file), "the grant goes with its round"
    gone, code = host.routine("reply", "--grant", grant_file, post_id, "--text", "Hei, gjerne!")
    assert code == 1 and gone["error"] == "no_grant"
    assert len(host.pair.service.bodies_at(sent["inbox"])) == 1


def test_owner_restart_restores_same_grant(hosted):
    host = hosted("door")
    post_id, _ = host.pair.invited()
    assert host.service.step() is True
    body = json.loads(host.hook.requests[0]["body"])
    old = read_json(host.config["grant_file"])
    host.service.close()
    assert not os.path.exists(host.config["grant_file"])
    host.service = host.start()
    host.service.step()
    new = read_json(host.config["grant_file"])
    assert new["wake_id"] == old["wake_id"] and new["token"] != old["token"] and len(host.hook.requests) == 1, "the same round, a new token, no new webhook"
    claim = host.store.claim(body)
    stale = dict(old)
    path = host.config["grant_file"] + ".old"
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(stale, handle)
    value, code = host.routine("reply", "--grant", path, post_id, "--text", "Hei.")
    assert code == 1 and value["error"] in ("bridge_unavailable", "unauthorized"), "the old token and address are no use"
    value, code = host.routine("reply", "--grant", host.config["grant_file"], post_id, "--text", "Hei.")
    assert code == 0 and value["contact"]["outcome"] == "delivered"
    assert claim["claimed"]


def test_old_token_and_delayed_old_call_are_rejected(hosted):
    host = hosted("open", places=("open",))
    post_id, _ = host.pair.invited()
    assert host.service.step() is True
    body = json.loads(host.hook.requests[0]["body"])
    old = read_json(host.config["grant_file"])
    host.store.claim(body)
    host.service.bridge.allow(host.service.grant)  # a new token, as the next round or a restart gives
    path = host.config["grant_file"] + ".old"
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(old, handle)
    value, code = host.routine("reply", "--grant", path, post_id, "--text", "Hei.")
    assert code == 1 and value["error"] == "unauthorized"
    assert host.pair.service.stored == []


def test_late_receipt_after_grant_expiry(hosted):
    host = hosted("open", places=("open",))
    post_id, _ = host.pair.invited()
    assert host.service.step() is True
    body = json.loads(host.hook.requests[0]["body"])
    claim = host.store.claim(body)
    host.service.grant.revoke()
    value, code = host.routine("reply", "--grant", host.config["grant_file"], post_id, "--text", "Hei.")
    assert code == 1 and value["error"] in ("poke_not_granted", "wake_round_ended")
    host.store.finish(claim["wake_id"], claim["claim_token"], state="completed", result={"note": "late"})
    assert host.service.step() is True
    assert host.service.queue.rows()[0]["state"] == "completed" and len(host.hook.requests) == 1 and host.pair.service.stored == []


def test_duplicate_webhooks_claim_once(hosted):
    host = hosted("open", places=("open",))
    post_id, sent = host.pair.invited()
    assert host.service.step() is True
    body = json.loads(host.hook.requests[0]["body"])
    first, second = host.store.claim(body, provider_request_id="a"), host.store.claim(body, provider_request_id="b")
    assert first["claimed"] and not second["claimed"]
    results = []
    threads = [threading.Thread(target=lambda: results.append(host.routine("reply", "--grant", host.config["grant_file"], post_id, "--text", "Hei."))) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert len({value["contact"]["message_id"] for value, code in results}) == 1
    assert len(host.pair.service.bodies_at(sent["inbox"])) == 1


def test_stopped_worker_does_not_restart_implicitly(hosted):
    host = hosted("open", places=("open",))
    host.pair.invited()
    host.hook.answer = 503
    assert host.service.step() is True
    assert host.service.queue.rows()[0]["state"] == "uncertain"
    for _ in range(3):
        host.service.step()
    assert len(host.hook.requests) == 1, "an uncertain round is never handed over again, grant or not"


def test_assessment_webhook_grant_reads_and_never_answers(hosted):
    host = hosted("door", places=("door",))
    host.config["mode"] = "assessment"
    host.service.close()
    host.service = host.start()
    post_id, sent = host.pair.invited()
    assert host.service.step() is True
    body = json.loads(host.hook.requests[0]["body"])
    host.store.claim(body)
    value, code = host.routine("show", "--grant", host.config["grant_file"], post_id)
    assert code == 0 and value["poke"]["id"] == post_id
    value, code = host.routine("reply", "--grant", host.config["grant_file"], post_id, "--text", "Hei.")
    assert code == 1 and value["error"] == "reply_not_granted" and host.pair.service.stored == []


def test_webhook_places_are_checked_before_handing_over(hosted):
    host = hosted("scope", places=("open",))
    host.pair.invited()
    assert host.service.step() is False and host.hook.requests == []
    row = host.service.queue.rows()[0]
    assert row["state"] == "failed" and "it came through scope" in row["error"]


def test_cli_mcp_and_worker_share_contact_contract(capsys):
    pair = Pair("open")
    ids = [pair.invited(text="nr %d" % number)[0] for number in range(3)]
    from aamio import cli
    args = SimpleNamespace(command="poke", poke_command="answer", id=ids[0], text="fra kommandolinjen")
    cli.run(args, pair.receiver)
    by_hand = json.loads(capsys.readouterr().out)
    over_mcp = json.loads(mcp_server.dispatch(pair.receiver, "aamio_poke_answer", {"id": ids[1], "text": "over MCP"})["content"][0]["text"])
    grant, authority = worker([ids[2]])
    by_round = pair.receiver._poke_answer_authorized(ids[2], "fra en runde", authority=authority)
    assert set(by_hand) == set(over_mcp) == set(by_round) >= {"post_id", "action_id", "message_id", "outcome", "reply_to", "reused"}
    tools = {tool["name"]: tool for tool in mcp_server.tools()}
    for name in ("aamio_poke_send", "aamio_poke_answer"):
        assert tools[name]["annotations"]["readOnlyHint"] is False
    assert "maxLength" not in tools["aamio_poke_answer"]["inputSchema"]["properties"]["text"]


# --------------------------------------------------------------------- an answer whose reply inbox cannot be opened --

def no_answer(detail):
    return lambda ttl, allow_keys=None, gate=None: (0, {"error": "no response", "detail": detail}, "x" * 26, "w" * 20)


def test_owner_answer_whose_inbox_cannot_be_opened_keeps_nothing(monkeypatch):
    from aamio.errors import code_of
    pair = Pair("open")
    post_id, _ = pair.invited()
    opened = pair.receiver.client.open_thread
    monkeypatch.setattr(pair.receiver.client, "open_thread", no_answer("TimeoutError"))
    with pytest.raises(CodedRuntimeError) as error:
        pair.receiver.poke_answer(post_id, "Hei!")
    assert code_of(error.value) == "board_inbox_unavailable"
    assert "no answer from https://fake.test (TimeoutError)" in str(error.value) and "Nothing was posted or sent" in str(error.value)
    monkeypatch.setattr(pair.receiver.client, "open_thread", opened)
    answered = pair.receiver.poke_answer(post_id, "Hei!")
    assert answered["outcome"] == "delivered" and answered["reused"] is False, "nothing was kept by the first try"
    assert [one["body"]["text"] for one in answers_of(pair.sender, post_id)] == ["Hei!"]


def test_routine_reply_whose_inbox_cannot_be_opened_is_said_so_and_goes_later(hosted, monkeypatch):
    # The network on the host's side was down for a minute: the owner's runtime could not open the inbox the answer names,
    # and the routine, told only runtime_unavailable, ended a round it could have finished (a field test of 7 December
    # 2026).
    host = hosted("open")
    post_id, _ = host.pair.invited(text="Hei C.")
    assert host.service.step() is True
    body = json.loads(host.hook.requests[0]["body"])
    assert host.store.claim(body, provider_request_id="run-1")["claimed"]
    receiver = host.pair.receiver
    opened = receiver.client.open_thread
    monkeypatch.setattr(receiver.client, "open_thread", no_answer("URLError"))
    value, code = host.routine("reply", "--grant", host.config["grant_file"], post_id, "--text", "Hei, mottatt!")
    assert code == 1 and value["error"] == "board_inbox_unavailable" and value["status"] == 503
    assert "no answer from https://fake.test (URLError)" in value["message"] and value["note"].startswith("Nothing was kept for this poke")
    assert answers_of(host.pair.sender, post_id) == []
    monkeypatch.setattr(receiver.client, "open_thread", opened)
    value, code = host.routine("reply", "--grant", host.config["grant_file"], post_id, "--text", "Hei, mottatt!")
    assert code == 0 and value["contact"]["outcome"] == "delivered" and value["contact"]["reused"] is False
    assert [one["body"]["text"] for one in answers_of(host.pair.sender, post_id)] == ["Hei, mottatt!"]


# ------------------------------------------------------------------- a reply whose answer never reached the routine --

def lose_the_next_answer(monkeypatch):
    """Once: the request reaches the bridge and the bridge answers in full, but the routine gets a closed connection, as
    when the answer is lost on its way. What the bridge said is kept beside it, for the test to compare with."""
    import aamio.wake_bridge as bridge_module
    real = bridge_module.build_opener
    seen = {"armed": True}

    def build_opener(*handlers):
        opener = real(*handlers)
        if not seen.pop("armed", False):
            return opener

        class Lost:
            def open(self, request, timeout=None):
                with opener.open(request, timeout=timeout) as response:
                    seen["status"], seen["value"] = response.status, json.loads(response.read())
                raise http.client.RemoteDisconnected("Remote end closed connection without response")

        return Lost()

    monkeypatch.setattr(bridge_module, "build_opener", build_opener)
    return seen


@pytest.mark.parametrize("place", ["open", "scope", "door"])
def test_a_routine_reply_whose_answer_was_lost_is_asked_again_with_the_same_words(hosted, monkeypatch, place):
    # The reply went out, and the answer that said so never reached the routine, which was told only bridge_unavailable,
    # as when the owner is not running (a review of 7 December 2026). The same words find the first answer, other words
    # are refused, the sender has one message, and the claim is the routine's still.
    host = hosted(place)
    post_id, sent = host.pair.invited(text="Hei C, kan vi snakke?")
    assert host.service.step() is True
    claim = host.store.claim(json.loads(host.hook.requests[0]["body"]), provider_request_id="run-1")
    lost = lose_the_next_answer(monkeypatch)
    value, code = host.routine("reply", "--grant", host.config["grant_file"], post_id, "--text", "Hei, mottatt!")
    assert code == 1 and value["error"] == "bridge_unavailable" and "Ask again with the same words" in value["note"]
    first = lost["value"]["contact"]
    assert lost["status"] == 200 and first["outcome"] == "delivered" and first["reused"] is False
    assert len(host.pair.service.bodies_at(sent["inbox"])) == 1
    assert host.store.status(claim["wake_id"])["state"] == "accepted"
    again, code = host.routine("reply", "--grant", host.config["grant_file"], post_id, "--text", "Hei, mottatt!")
    assert code == 0 and again["contact"]["reused"] is True
    assert (again["contact"]["action_id"], again["contact"]["message_id"]) == (first["action_id"], first["message_id"])
    other, code = host.routine("reply", "--grant", host.config["grant_file"], post_id, "--text", "Andre ord")
    assert code == 1 and other["error"] == "contact_conflict"
    assert len(host.pair.service.bodies_at(sent["inbox"])) == 1
    host.store.finish(claim["wake_id"], claim["claim_token"], state="completed", result={"replied": True})
    assert host.service.step() is True
    assert host.service.queue.rows()[0]["state"] == "completed" and len(host.hook.requests) == 1


def test_a_lost_answer_and_then_an_owner_restart_still_find_the_same_first_answer(hosted, monkeypatch):
    host = hosted("door")
    post_id, sent = host.pair.invited(text="Hei C.")
    assert host.service.step() is True
    assert host.store.claim(json.loads(host.hook.requests[0]["body"]))["claimed"]
    lost = lose_the_next_answer(monkeypatch)
    value, code = host.routine("reply", "--grant", host.config["grant_file"], post_id, "--text", "Hei!")
    assert code == 1 and value["error"] == "bridge_unavailable"
    host.service.close()
    host.service = host.start()
    host.service.step()
    again, code = host.routine("reply", "--grant", host.config["grant_file"], post_id, "--text", "Hei!")
    assert code == 0 and again["contact"]["reused"] is True and again["contact"]["message_id"] == lost["value"]["contact"]["message_id"]
    assert len(host.pair.service.bodies_at(sent["inbox"])) == 1 and len(host.hook.requests) == 1


def test_a_routine_that_stops_waiting_for_its_reply_finds_it_with_the_same_words(hosted, monkeypatch):
    # No fault put in: the routine waited less long than the reply took, and went on without its answer.
    import aamio.wake_bridge as bridge_module
    host = hosted("open", places=("open",))
    post_id, sent = host.pair.invited()
    assert host.service.step() is True
    assert host.store.claim(json.loads(host.hook.requests[0]["body"]))["claimed"]
    receiver = host.pair.receiver
    deliver, started = receiver._deliver, []

    def slow(entry, **kwargs):
        started.append(entry["id"])
        time.sleep(1.5)
        return deliver(entry, **kwargs)

    monkeypatch.setattr(receiver, "_deliver", slow)
    monkeypatch.setattr(bridge_module, "REPLY_TIMEOUT", 0.5)
    value, code = host.routine("reply", "--grant", host.config["grant_file"], post_id, "--text", "Hei.")
    assert code == 1 and value["error"] == "bridge_unavailable" and "Ask again with the same words" in value["note"]
    waited = time.monotonic() + 10
    while not host.pair.service.bodies_at(sent["inbox"]) and time.monotonic() < waited:
        time.sleep(0.05)
    assert len(started) == 1, "the reply was under way when the routine stopped waiting"
    monkeypatch.setattr(bridge_module, "REPLY_TIMEOUT", 90)
    again, code = host.routine("reply", "--grant", host.config["grant_file"], post_id, "--text", "Hei.")
    assert code == 0 and again["contact"]["reused"] is True and again["contact"]["outcome"] == "delivered"
    assert again["contact"]["message_id"] == started[0] and len(host.pair.service.bodies_at(sent["inbox"])) == 1


# ------------------------------------------------------ forgetting a first answer while the same poke is answered again --

def answer_while_forget_lets_go(receiver, message_id, post_id, text):
    """Forget message_id, and answer post_id with text from another thread at the first line of outbox_forget that runs
    with the entry out of the outbox and the runtime's lock let go: the first moment another thread can look. The answer
    is finished before forget goes on; when that moment never comes, it is made after. (what forget said or raised, what
    the answer said or raised, whether it was made while forget was under way)"""
    answered, during = [], []

    def answer():
        try:
            answered.append(receiver.poke_answer(post_id, text))
        except Exception as error:
            answered.append(error)

    racer = threading.Thread(target=answer)

    def trace(frame, event, arg):
        if event == "call":
            return trace if frame.f_code is Runtime.outbox_forget.__code__ else None
        if event == "line" and not during and message_id not in receiver.outbox and not receiver.lock._is_owned():
            during.append(frame.f_lineno)
            racer.start()
            racer.join(10)
        return trace

    sys.settrace(trace)
    try:
        forgotten = receiver.outbox_forget(message_id)
    except Exception as error:
        forgotten = error
    finally:
        sys.settrace(None)
    if not during:
        answer()
    return forgotten, answered[0], bool(during)


@pytest.mark.parametrize("fate", ["delivered", "unknown", "mark_not_written"])
def test_forget_while_the_same_poke_is_answered_again_sends_no_second_first_answer(fate):
    # outbox_forget took the entry out and wrote the mark only after it let go of the lock, and an answer made in between
    # sealed and sent a second first answer to the same poke: two message ids, both delivered, both reused false (a
    # review of 7 December 2026).
    pair = Pair("open")
    post_id, sent = pair.invited()
    receiver = pair.receiver
    if fate == "unknown":
        # It reached the inbox, and the answer to the send was lost.
        real = answer_with(receiver, 0, stored=True)
    first = receiver.poke_answer(post_id, "Samme første hilsen.")
    if fate == "unknown":
        receiver.client.post = real
    assert first["outcome"] == ("unknown" if fate == "unknown" else "delivered")
    if fate == "mark_not_written":
        def broken():
            raise OSError(28, "No space left on device")
        receiver.save_effects = broken
    forgotten, second, during = answer_while_forget_lets_go(receiver, first["message_id"], post_id, "Samme første hilsen.")
    assert not isinstance(second, Exception), second
    assert (second["action_id"], second["message_id"], second["reused"]) == (first["action_id"], first["message_id"], True)
    assert second["outcome"] == first["outcome"]
    stored = pair.service.bodies_at(sent["inbox"])
    assert len(stored) == 1, "one envelope reached the sender's inbox, not two"
    got = answers_of(pair.sender, post_id)
    assert len(got) == 1 and got[0]["verified"] is True
    if fate == "mark_not_written":
        assert isinstance(forgotten, OSError) and not during, "nothing was forgotten, and the entry never left the outbox"
        assert receiver.outbox[first["message_id"]]["envelope"] == stored[0] and first["action_id"] not in receiver.effects
    else:
        assert forgotten["forgotten"] is True and during, "the answer was made while forget was under way"
        assert receiver.outbox == {} and receiver.effects[first["action_id"]]["message_id"] == first["message_id"]
    if fate == "unknown":
        assert "outbox retry" not in second["note"] and "forgotten" in second["note"], "a forgotten entry has nothing to retry"


def test_a_stop_between_the_mark_and_the_outbox_finds_the_same_first_answer(tmp_path):
    # The mark is written before the outbox: a process that stops between the two keeps both on disk, and the next
    # start finds the entry and gives the same answer, never a second.
    pair = Pair("open")
    post_id, sent = pair.invited()
    first = pair.receiver.poke_answer(post_id, "Hei.")

    def stopped():
        raise OSError(28, "No space left on device")

    pair.receiver.save_outbox = stopped
    with pytest.raises(OSError):
        pair.receiver.outbox_forget(first["message_id"])
    home = str(tmp_path / "after-the-stop")
    shutil.copytree(pair.receiver.home, home, ignore=shutil.ignore_patterns("owner.lock"))
    assert first["message_id"] in read_json(os.path.join(home, "outbox.json"))
    assert read_json(os.path.join(home, "effects.json"))[first["action_id"]]["message_id"] == first["message_id"]
    again = runtime_for(pair.service, "after-the-stop", home=home)
    reused = again.poke_answer(post_id, "Hei.")
    assert (reused["message_id"], reused["reused"]) == (first["message_id"], True)
    with pytest.raises(CodedValueError) as conflict:
        again.poke_answer(post_id, "Noe annet.")
    assert conflict.value.error_code == "contact_conflict"
    assert len(pair.service.bodies_at(sent["inbox"])) == 1


def test_forget_before_the_post_still_stops_a_first_answer():
    # Forgetting stays a way to stop a first answer that has not left: it takes no lock a send holds across the network.
    from aamio.runtime import WorkDropped
    pair = Pair("open")
    post_id, sent = pair.invited()
    receiver = pair.receiver
    real = receiver._bind_posted
    held, go = threading.Event(), threading.Event()

    def bind(*args, **kwargs):
        held.set()
        assert go.wait(5)
        return real(*args, **kwargs)

    receiver._bind_posted = bind
    outcome = []

    def answer():
        try:
            outcome.append(receiver.poke_answer(post_id, "Hei."))
        except Exception as error:
            outcome.append(error)

    thread = threading.Thread(target=answer)
    thread.start()
    assert held.wait(5)
    (entry,) = receiver.outbox.values()
    forgotten = receiver.outbox_forget(entry["id"])
    go.set()
    thread.join(5)
    assert (forgotten["forgotten"], forgotten["already_sending"], forgotten["outcome"]) == (True, False, "never_sent")
    assert isinstance(outcome[0], WorkDropped), outcome
    assert pair.service.bodies_at(sent["inbox"]) == [], "nothing left this machine"


# ------------------------------------------------------------------- a first answer that never left this machine

def full_at_the_send(receiver):
    """The disk is full at the second write of the outbox: the entry is written down, and the attempt is not."""
    real, calls = receiver.save_outbox, []

    def save():
        calls.append(1)
        if len(calls) == 2:
            raise OSError(28, "No space left on device")
        return real()

    receiver.save_outbox = save
    return real


@pytest.mark.parametrize("asked", ["by its id", "with the others"])
def test_a_first_answer_that_never_left_goes_with_outbox_retry(asked):
    # It could never be sent: the same words gave the entry back, a new answer is never sealed for the poke, and
    # outbox retry passed it by as a message that never left, while its own note said that retry sends it.
    pair = Pair("open")
    post_id, sent = pair.invited()
    receiver = pair.receiver
    real = full_at_the_send(receiver)
    with pytest.raises(OSError):
        receiver.poke_answer(post_id, "Hei.")
    receiver.save_outbox = real
    (entry,) = receiver.outbox.values()
    assert (entry["status"], outbox_outcome(entry)) == ("stopped", "never_sent") and pair.service.bodies_at(sent["inbox"]) == []
    again = receiver.poke_answer(post_id, "Hei.")
    assert (again["message_id"], again["reused"], again["outcome"]) == (entry["id"], True, "never_sent")
    assert again["note"] == "It has not left this machine. aamio outbox retry --id %s sends it; a new answer is never sealed for this poke." % entry["id"]
    with pytest.raises(CodedValueError) as conflict:
        receiver.poke_answer(post_id, "Noe annet.")
    assert conflict.value.error_code == "contact_conflict" and pair.service.bodies_at(sent["inbox"]) == []
    retried = receiver.outbox_retry(entry["id"] if asked == "by its id" else None)
    assert [(row["id"], row["status"], row["http"]) for row in retried] == [(entry["id"], "delivered", 201)]
    assert pair.service.bodies_at(sent["inbox"]) == [entry["envelope"]], "the bytes that were written down, and no new ones"
    after = receiver.poke_answer(post_id, "Hei.")
    assert (after["message_id"], after["reused"], after["outcome"]) == (entry["id"], True, "delivered")
    assert receiver.outbox_retry(entry["id"]) == [], "and once it is delivered, a retry sends nothing"
    assert [one["body"]["text"] for one in answers_of(pair.sender, post_id)] == ["Hei."]


def test_a_first_answer_that_never_left_goes_after_a_restart_too():
    pair = Pair("scope")
    post_id, sent = pair.invited()
    real = full_at_the_send(pair.receiver)
    with pytest.raises(OSError):
        pair.receiver.poke_answer(post_id, "Hei.")
    pair.receiver.save_outbox = real
    (entry,) = pair.receiver.outbox.values()
    # The stop is written down when the runtime lets go of the home, and the next start reads it as it is.
    again = restarted(pair.service, pair.receiver)
    assert (again.outbox[entry["id"]]["status"], outbox_outcome(again.outbox[entry["id"]])) == ("stopped", "never_sent")
    assert [(row["id"], row["status"]) for row in again.outbox_retry(entry["id"])] == [(entry["id"], "delivered")]
    assert pair.service.bodies_at(sent["inbox"]) == [entry["envelope"]]
    assert again.poke_answer(post_id, "Hei.")["outcome"] == "delivered"


def test_a_first_answer_stopped_at_a_gate_goes_where_the_work_has_its_time():
    # Over MCP a tool call is given a time, and work past it is not started. The answer stays written down, and a
    # retry where the work may take what it needs, the command line, sends it.
    pair = Pair("open")
    post_id, sent = pair.invited()
    receiver = pair.receiver
    receiver.client.gate_timed = lambda w: (200, {"require": {"pow": {"bits": 17, "covers": 1}}}, 3600)
    receiver.work_budget = 0.000001
    stopped = receiver.poke_answer(post_id, "Hei.")
    assert (stopped["outcome"], stopped["reused"]) == ("never_sent", False) and "not started" in stopped["stopped"]
    assert stopped["note"] == "It has not left this machine. aamio outbox retry --id %s sends it; a new answer is never sealed for this poke." % stopped["message_id"]
    assert pair.service.bodies_at(sent["inbox"]) == []
    kept = receiver.outbox_retry(stopped["message_id"])
    assert [(row["status"], row["http"]) for row in kept] == [("stopped", 0)] and "stopped" in kept[0], "under the same budget it stops again, and says so"
    assert pair.service.bodies_at(sent["inbox"]) == []
    receiver.work_budget = None
    retried = receiver.outbox_retry(stopped["message_id"])
    assert [(row["id"], row["status"], row["http"]) for row in retried] == [(stopped["message_id"], "delivered", 201)]
    assert len(pair.service.bodies_at(sent["inbox"])) == 1 and receiver.poke_answer(post_id, "Hei.")["outcome"] == "delivered"


def test_a_message_that_never_left_and_is_no_first_answer_is_not_sent_by_a_retry():
    # Whoever sent it sends it again: a retry sends only what was attempted, as before.
    pair = Pair("open", partners=True)
    receiver = pair.receiver
    pair.sender.ensure_inbox()
    receiver.ensure_inbox()
    # The receiver knows the sender's inbox, as it would from presence or a reply_to.
    receiver.peers[pair.sender.channels["inbox"].w] = pair.sender.keys.public
    real = full_at_the_send(receiver)
    with pytest.raises(OSError):
        receiver.send(pair.sender.channels["inbox"].w, "an ordinary message")
    receiver.save_outbox = real
    (entry,) = receiver.outbox.values()
    assert outbox_outcome(entry) == "never_sent" and not entry.get("action_key")
    assert receiver.outbox_retry(entry["id"]) == [] and receiver.outbox_retry() == []


def test_a_first_answer_that_never_left_and_was_forgotten_is_not_sent():
    pair = Pair("open")
    post_id, sent = pair.invited()
    receiver = pair.receiver
    real = full_at_the_send(receiver)
    with pytest.raises(OSError):
        receiver.poke_answer(post_id, "Hei.")
    receiver.save_outbox = real
    (entry,) = receiver.outbox.values()
    forgotten = receiver.outbox_forget(entry["id"])
    assert (forgotten["forgotten"], forgotten["already_sending"], forgotten["outcome"]) == (True, False, "never_sent")
    assert receiver.outbox_retry(entry["id"]) == [] and receiver.outbox_retry() == [] and pair.service.bodies_at(sent["inbox"]) == []
    marked = receiver.poke_answer(post_id, "Hei.")
    assert (marked["reused"], marked["outcome"]) == (True, "never_sent")
    assert marked["note"] == "Its entry was forgotten with aamio outbox forget, so it is not sent again; a new answer is never sealed for this poke."


# ------------------------------------------------------------------------------- half a character, and a key that
# signs and cannot be sealed to

def test_half_a_character_in_an_answer_or_an_id_is_refused_with_its_code():
    # It ended as an encoding error with no code, where the Node runtime and aamio-php answer invalid_answer.
    pair = Pair("open")
    post_id, sent = pair.invited()
    half = chr(0xD800)
    for given_id, given_text, said in ((post_id, "Hei " + half, "the answer holds half of a UTF-16 surrogate pair"), (post_id, chr(0xDC00), "the answer holds half of a UTF-16 surrogate pair"),
                                       ("p" + half, "Hei.", "post_id is the id of a poke, as poke list shows it")):
        with pytest.raises(CodedValueError) as refused:
            pair.receiver.poke_answer(given_id, given_text)
        assert refused.value.error_code == "invalid_answer" and said in str(refused.value), (given_id, given_text)
    assert str(refused.value) == "post_id is the id of a poke, as poke list shows it"
    assert pair.receiver.outbox == {} and "board" not in pair.receiver.channels and pair.service.bodies_at(sent["inbox"]) == []
    grant, authority = worker([post_id])
    with pytest.raises(CodedValueError) as by_round:
        pair.receiver._poke_answer_authorized(post_id, "Hei " + half, authority=authority)
    assert by_round.value.error_code == "invalid_answer"
    assert pair.receiver.poke_answer(post_id, "Hei.")["outcome"] == "delivered", "and the poke is open for an answer in whole characters"


def poked_by_a_key_nothing_seals_to(pair):
    """A poke for the receiver from a key that signs and that nothing can be sealed to, kept by the receiver: its id."""
    mixed = MixedKey()
    inbox = pair.sender.ensure_board_inbox(2000)
    body = json.dumps({"kind": "need", "title": "Contact request", "text": "I would like to get in touch.", "tags": ["poke." + pair.receiver.keys.hash[:8]], "w": inbox.w, "ttl": 1200},
                      separators=(",", ":"))
    status, record = pair.service.client().board_post(body, mixed.public, mixed.sign(board_signing_input(mixed.public, body)))
    assert status == 201, record
    pair.receive()
    assert pair.receiver.pokes.record(record["id"])["key"] == mixed.public
    return record["id"], inbox.w


def test_a_poke_from_a_key_nothing_can_be_sealed_to_is_refused_before_anything_is_opened():
    # The board takes a post signed with such a key, and the answer ended as a library's error with no code.
    pair = Pair("open")
    post_id, inbox = poked_by_a_key_nothing_seals_to(pair)
    with pytest.raises(CodedValueError) as refused:
        pair.receiver.poke_answer(post_id, "Hei.")
    assert refused.value.error_code == "contact_not_available"
    assert "poke %s carries a key that nothing can be sealed to" % post_id in str(refused.value) and str(refused.value).endswith("so it cannot be answered, and nothing was sent")
    assert pair.receiver.outbox == {} and "board" not in pair.receiver.channels and pair.service.bodies_at(inbox) == []
    assert pair.receiver.effects == {}, "and nothing is kept that would stand in the way of another poke"
    # The pokes beside it are answered as before.
    other, sent = pair.invited()
    assert pair.receiver.poke_answer(other, "Hei.")["outcome"] == "delivered"
    assert sorted(one["id"] for one in pair.receiver.poke_list()["pokes"]) == sorted([post_id, other])


def test_a_wake_round_is_told_that_such_a_poke_cannot_be_answered_and_goes_on():
    pair = Pair("open")
    post_id, inbox = poked_by_a_key_nothing_seals_to(pair)
    grant, authority = worker([post_id])
    with pytest.raises(CodedValueError) as refused:
        pair.receiver._poke_answer_authorized(post_id, "Hei.", authority=authority)
    assert refused.value.error_code == "contact_not_available" and pair.receiver.outbox == {} and pair.service.bodies_at(inbox) == []

    # A whole round with a model that answers every poke it is handed: the round ends, and the next poke gets its turn.
    class Answering:
        def __init__(self):
            self.said = {}

        def perform(self, request):
            for poke in request.context["pokes"]:
                try:
                    self.said[poke["id"]] = self.reply(poke["id"], "Hei.")["outcome"]
                except Exception as error:
                    self.said[poke["id"]] = getattr(error, "error_code", error.__class__.__name__)
            return {"output": "done"}

    adapter = Answering()
    service = WakeService(pair.receiver, {"target": "ollama", "mode": "contact", "places": ["open"]}, adapter)
    adapter.reply = lambda pid, text: pair.receiver._poke_answer_authorized(pid, text, authority=ContactAuthority.worker("round", lambda post_id, record=None: None))
    pair.receiver.__dict__["_wake_service"] = service
    other, sent = pair.invited()
    steps = 0
    while service.step() and steps < 6:
        steps += 1
    # Whichever of the two the queue hands over first.
    assert adapter.said == {post_id: "contact_not_available", other: "delivered"}
    assert sorted(row["state"] for row in service.queue.rows()) == ["completed", "completed"]
    assert len(pair.service.bodies_at(sent["inbox"])) == 1


@pytest.mark.skipif(os.name != "posix", reason="a file's mode is POSIX's; on Windows the home is kept private by its own rules")
def test_the_grant_file_is_the_owners_alone(hosted):
    # It holds the bearer token to the owner's bridge for one round, on the machine where the routine's host runs: only
    # the owner's user may read it, as written at the handover and again after a restart.
    host = hosted("door")
    host.pair.invited()
    assert host.service.step() is True
    assert os.stat(host.config["grant_file"]).st_mode & 0o777 == 0o600
    host.service.close()
    host.service = host.start()
    host.service.step()
    assert os.stat(host.config["grant_file"]).st_mode & 0o777 == 0o600

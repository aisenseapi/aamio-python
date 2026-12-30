"""The side that asks: one question to a model partner, and its answer.

The question goes with a fresh id, and again under the same id every `every` seconds until the answer comes or the
wait is over. Asking again is safe: the partner answers a question once, and the same id gets the answer already made.
An answer is taken only from the partner's own key and only under this question's id, so a copy that comes twice, or an
answer to an earlier question, is never taken for this one.
"""

import http.client
import json
import os
import re
import ssl
import time
from contextlib import closing

from aamio import ask as aamio_ask
from aamio import gate as aamio_gate
from aamio.client import DEFAULT_HOST, AamioClient, make_read_key, write_address
from aamio.crypto import Keys, b64url, board_delete_signing_input, board_signing_input, hash_prefix, is_envelope, is_key, sha256hex, thread_signing_input, unb64url
from aamio.errors import code_of
from aamio.runtime import SendFailed

from . import protocol

KNOCK_TTL = 900        # seconds the inbox made for one question lives
KNOCK_WORK = 16        # bits of proof of work it asks of who writes to it: what an open partner does by default
ASK_ALIAS = "https://aamio.at/ask"
ASK_TIMEOUT = 5         # seconds for the HTTPS lookup, before the wait for the partner


class ReadFailed(RuntimeError):
    """Reading the asking home failed after a send was attempted. The outcome remains unknown."""

    def __init__(self, message, other_messages=0):
        super().__init__(message)
        self.other_messages = other_messages


def _request_id(question, request_id, error=ValueError):
    if not isinstance(question, str) or not question.strip():
        raise error("the question is empty")
    # An empty id from a script is not permission to ask a new, possibly metered question.
    if request_id is None:
        return protocol.new_id()
    if not isinstance(request_id, str) or not protocol.ID.fullmatch(request_id):
        raise error("an id is 32 lowercase hex characters")
    return request_id


def ask(rt, partner, question, request_id=None, wait=120, every=45, log=None, clock=time.monotonic, *, retry=None):
    """The answer as a dict (id, kind, code, text, re, sha256, via, asked, asked_as, other_messages), or None after wait
    seconds.

    asked_as lists the sha256 of each ask that went, so re can be checked against them. other_messages counts what else
    read handed over meanwhile: the asking home should be one that has nothing else to read, since what read hands over
    here is not read again elsewhere.
    """
    log = log or (lambda line: None)
    found = rt.partner_by_key(partner) if is_key(str(partner)) else rt.partner_by_name(partner)
    if found is None:
        raise ValueError("%s is not a partner in this home: aamio partner add NAME KEY first" % partner)
    # One token for a deliberate retry, shared by every automatic retransmission.
    # The CLI also supplies an ID on the first attempt, so it passes retry explicitly.
    if retry is None:
        retry = request_id is not None
    request_id = _request_id(question, request_id)
    fields = protocol.ask_data(request_id, retry=protocol.new_retry() if retry else None)
    deadline = clock() + wait
    next_ask = None
    asked = []
    unsettled = False
    refused = False
    others = 0
    while True:
        now = clock()
        # A zero wait still sends once. A read that took the rest of the wait must not trigger a repeat.
        if next_ask is not None and now >= deadline:
            return None
        if not refused and (next_ask is None or now >= next_ask):
            try:
                sent = rt.send(found["key"], question, data=fields)
                asked.append(sent.get("sha256"))
                log("asked %s as %s (%s)" % (found["name"], request_id, sent.get("status") or "stored"))
            except Exception as error:
                if isinstance(error, SendFailed) and error.outcome not in ("never_sent", "refused"):
                    unsettled = True
                if isinstance(error, SendFailed) and error.status == 403:
                    # A later refusal cannot undo a previous delivery or settle a lost response.
                    if not asked and not unsettled:
                        raise ValueError("The inbox refused this question (HTTP 403). Check the address and whether this key may write there.") from None
                    refused = True
                    log("HTTP 403 on a repeated ask. Waiting only for an earlier answer.")
                else:
                    log("the question could not be confirmed (%s). Asking again in %d s" % (code_of(error), every))
            next_ask = clock() + every
        left = deadline - clock()
        if left <= 0:
            return None
        try:
            entries = rt.read(wait=max(1, min(5, int(left))))
        except (RuntimeError, OSError) as error:
            raise ReadFailed("could not read the asking home (%s)" % code_of(error), others) from None
        # The runtime advanced the cursor for the whole batch, even for messages after the answer.
        others += len(entries)
        for entry in entries:
            reply = protocol.parse_reply(entry, found["key"], request_id,
                                         peer=getattr(getattr(rt, "keys", None), "public", None), question=question)
            # A delayed failure from a previous invocation can precede the new
            # result. A saved successful answer remains valid across attempts.
            if (retry and reply is not None and reply["kind"] == "error"
                    and reply["code"] in ("unreachable", "no_model") and reply["re"] not in asked):
                continue
            if reply is not None:
                reply.update(asked=len(asked), asked_as=asked, other_messages=others - 1)
                return reply


class KnockFailed(ValueError):
    """The question could not be asked: what stopped it, in words for whoever typed the command."""


def poke_url(key):
    """The stable contact link used by the field terminal. It contains only a public key."""
    return "https://poke.aamio.at/%s#key=%s" % (hash_prefix(key), key)


def _ask_link():
    """Ask the public domain once for its choice of partner. Never visit the Location."""
    try:
        with closing(http.client.HTTPSConnection("aamio.at", timeout=ASK_TIMEOUT, context=ssl.create_default_context())) as conn:
            conn.request("HEAD", "/ask")
            with conn.getresponse() as response:
                locations = response.headers.get_all("Location", [])
                if response.status != 302 or len(locations) != 1:
                    raise KnockFailed("expected one contact link in a 302 response from " + ASK_ALIAS)
                return locations[0]
    except (OSError, http.client.HTTPException) as error:
        raise KnockFailed("could not look up %s (%s)" % (ASK_ALIAS, type(error).__name__)) from None


def poke_key(target, *, host=None):
    """A key and a full contact link are local. Only the exact public alias makes an HTTPS request."""
    alias = target in (ASK_ALIAS, ASK_ALIAS + "/")
    if alias:
        if (host or os.environ.get("AAMIO_HOST") or DEFAULT_HOST).rstrip("/") != DEFAULT_HOST:
            raise KnockFailed(ASK_ALIAS + " names a partner on the public service; with another service, name the partner by its key or link")
        target = _ask_link()
    if not alias and isinstance(target, str) and re.fullmatch(r"[A-Za-z0-9_-]{43}", target):
        key = target
    elif isinstance(target, str) and re.fullmatch(r"https://poke\.aamio\.at/[0-9a-f]{8}#key=[A-Za-z0-9_-]{43}", target):
        key = target.split("#key=")[1]
        if poke_url(key) != target:
            raise KnockFailed("the poke URL prefix does not match its public key")
    elif alias:
        raise KnockFailed("expected a full https://poke.aamio.at/PREFIX#key=KEY contact link from " + ASK_ALIAS)
    else:
        raise KnockFailed("with --poke the partner is named by its key (43 characters), https://poke.aamio.at/PREFIX#key=KEY or " + ASK_ALIAS)
    if not is_key(key) or b64url(unb64url(key)) != key:
        raise KnockFailed("the partner's public key must be canonical base64url")
    return key


def knock(partner_key, question, host=None, board=None, wait=120, request_id=None, log=None, clock=time.monotonic, client=None, notes=None):
    """Ask an open partner as a key it has never seen, and give its answer as ask() does, or None after wait seconds.

    A key and an inbox are made for this one question and taken down after it. The partner is poked on the board, its
    greeting names the address of its door, the question goes there sealed, and the answer comes to the inbox. Nothing
    of a home is used or changed. What is public: that this key poked that partner, while the poke stands. The
    question and the answer are sealed.

    Every call is a new key, and so a new asker to the partner: a question asked again in a new call is a new question
    there, whatever id it carries. notes, when given, is a list that gets what whoever typed the command should be
    told beside the answer, as that it is not known whether the question arrived.
    """
    log = log or (lambda line: None)
    notes = notes if notes is not None else []
    request_id = _request_id(question, request_id, KnockFailed)
    partner_key = poke_key(partner_key, host=getattr(client, "host", host))
    if client is None:
        service = (host or os.environ.get("AAMIO_HOST") or DEFAULT_HOST).rstrip("/")
        if not board and not os.environ.get("AAMIO_BOARD") and service != DEFAULT_HOST:
            # The board is named apart from the service. Left out, it is the public one, and the poke would be posted
            # there, for a partner that looks for it on the board of its own service.
            raise KnockFailed("the service is %s, and no board is named: say which board the poke is posted on, with --board or AAMIO_BOARD. "
                              "Left out, it would be the public board" % service)
        client = AamioClient(host, board=board)
    keys = Keys.generate()
    read_key = make_read_key()
    inbox = write_address(read_key)
    deadline = clock() + wait
    status, opened = client.call("PUT", "/" + inbox, {"ttl": KNOCK_TTL, "allow": ["*"], "gate": {"require": {"pow": {"bits": KNOCK_WORK}, "per_key": 20}}},
                                 {"X-Read": read_key})
    if status != 201:
        raise KnockFailed("an inbox for the answer could not be opened at %s (%s)" % (client.host, status))
    post_id = None
    cursor = 0

    def read(wanted):
        """The first message from the partner that opens here and that wanted takes, or None when the wait is over."""
        nonlocal cursor
        while clock() < deadline:
            began = clock()
            status, data = client.read(inbox, read_key, after=cursor, wait=max(1, min(10, int(deadline - clock()))))
            if status in (404, 410):
                raise KnockFailed("the inbox for the answer is gone (%s)" % status)
            for message in (data.get("messages") or []) if status == 200 and isinstance(data, dict) else []:
                cursor = max(cursor, int(message.get("seq") or 0))
                if message.get("verified") is not True or message.get("from") != partner_key or not is_envelope(message.get("body") or ""):
                    continue
                try:
                    body = json.loads(keys.open(partner_key, message["body"]).decode("utf-8"))
                except Exception:
                    continue
                if isinstance(body, dict) and wanted(body):
                    return message, body
            # The service holds the call until something comes. One that came back at once with nothing, or with no
            # answer at all, is not made again without a pause.
            if clock() - began < 1:
                time.sleep(min(0.5 if status == 200 else 2, max(0, deadline - clock())))
        return None, None

    try:
        status, described = client.board_descriptor()
        if status != 200:
            # What the board advises is not known, which is not the same as that it advises none: a partner asks the
            # board only for pokes that carry the work, and one posted without it would stand there unseen.
            raise KnockFailed("the board at %s did not say what work it advises a post to carry (%s), so nothing was posted" % (client.board, status))
        tag = "poke." + hash_prefix(partner_key)
        post = {"kind": "need", "title": "Poke", "text": "A question for the model you answer with. Please say where to ask.", "tags": [tag], "w": inbox, "ttl": 600}
        body = json.dumps(post, separators=(",", ":"))
        bits = aamio_gate.board_advised_bits(described)
        status, posted = client.board_post(body, keys.public, keys.sign(board_signing_input(keys.public, body)), aamio_gate.solve_board(keys.public, body, bits) if bits else None)
        if status == 0 or 500 <= status < 600:
            # It went out, and nothing says whether the board took it. This key has posted nothing else, so what the
            # board lists for it under the tag is the poke, and it is taken down with the rest when this is over.
            found, mine = client.board_find({"key": keys.public, "tags": [tag]})
            listed = (mine.get("posts") or []) if found == 200 and isinstance(mine, dict) else []
            posted = next((one for one in listed if isinstance(one, dict) and one.get("id")), None)
            if posted is None:
                raise KnockFailed("it is not known whether the poke was posted on %s (%s), and the board does not list it" % (client.board, status))
        elif status not in (200, 201) or not isinstance(posted, dict) or not posted.get("id"):
            raise KnockFailed("the poke could not be posted on %s (%s)" % (client.board, status))
        post_id = posted["id"]
        log("poked %s as %s, a key made for this question" % (hash_prefix(partner_key), keys.public))
        # The greeting to this poke, and no other: the inbox is named on a public post, so the partner can be made to
        # write a greeting here for a post that is somebody else's.
        _, greeting = read(lambda body: aamio_ask.greets(body, post_id))
        if greeting is None:
            return None
        door = greeting["reply_to"]
        log("greeted: %s" % protocol.shown(str(greeting.get("text") or "")[:200]))
        envelope = keys.seal(partner_key, json.dumps({"text": question, "reply_to": inbox, "data": protocol.ask_data(request_id)}, ensure_ascii=False,
                                                     separators=(",", ":")).encode("utf-8"))
        for attempt in range(4):
            checked = client.gate_timed(door)
            status, gate, left = checked
            if status in (404, 410):
                raise KnockFailed("the door the greeting named is gone (%s): run the command again" % status)
            if status == 200 and isinstance(gate, dict):
                break
            if attempt == 3 or clock() + 2 >= deadline:
                raise KnockFailed("the gate of the door could not be read (%s), so the question was not sent" % status)
            # A gate that could not be read is not a door without one: the question is not sent on a guess.
            time.sleep(2)
        plan = aamio_gate.plan(gate, door, client.host, left)
        work = None
        if plan.get("bits"):
            work = aamio_gate.solve(door, keys.public, envelope, plan["bits"], deadline=time.monotonic() + max(1, deadline - clock()))
            if work is None:
                raise KnockFailed("the door asks for %d bits of proof of work, which was not found in the time left" % plan["bits"])
        status, said = client.post(door, envelope, keys.public, keys.sign(thread_signing_input(door, envelope)), "application/json", work,
                                   expect=getattr(checked, "instance", None) or "open")
        if status in (404, 410, 412):
            raise KnockFailed("the door the greeting named is gone (%s): run the command again" % status)
        if status == 0 or 500 <= status < 600:
            # It went out, and may be at the door: the answer is waited for all the same, and whoever asked is told.
            notes.append("it is not known whether the question arrived at the door (%s)" % ("no answer" if status == 0 else status))
            log("asked at the door %s as %s, and it is not known whether the question arrived (%s)" % (door, request_id, status))
        elif status != 201:
            raise KnockFailed("the question was not taken at the door (%s): %s" % (status, (said or {}).get("error") if isinstance(said, dict) else said))
        else:
            log("asked at the door %s as %s" % (door, request_id))
        envelope_sha = sha256hex(envelope)
        message, answer = read(lambda body: aamio_ask.answers(body, request_id, envelope_sha))
        if answer is None:
            return None
        spec = aamio_ask.spec_of(answer)
        reply = {"id": request_id, "kind": spec["kind"], "code": spec.get("code"), "text": answer.get("text"), "re": answer.get("re"),
                 "sha256": message.get("sha256"), "via": "door", "asked": 1, "asked_as": [], "other_messages": 0}
        try:
            return protocol.with_receipt(reply, spec, partner_key, keys.public, question)
        except ValueError as error:
            raise KnockFailed(str(error)) from None
    except aamio_gate.GateStop as stop:
        raise KnockFailed("the door's gate cannot be met: %s" % stop) from None
    finally:
        # The poke and the inbox were for this question alone.
        if post_id is not None:
            gone = json.dumps({"at": int(time.time())})
            client.board_withdraw(post_id, gone, keys.sign(board_delete_signing_input(post_id, gone)))
        client.delete(inbox, read_key)

"""Ask a model partner one question as a key it has never seen: aamio ask.

    aamio ask https://aamio.at/ask "Reply with just the number. What is 14 plus 19?"

The partner is an open one, as an aamio-ollama worker with open and poke set: it answers keys nobody listed through a
door of its own. This is the asking side of that protocol, so whoever asks needs aamio and nothing else, and no model.

The partner is named by its key, by its whole poke link https://poke.aamio.at/PREFIX#key=KEY, or by the public shortcut
https://aamio.at/ask, which aamio.at answers with the link of the partner it has chosen. A key is made for the one
question, the partner is poked on the board, its greeting names its door, the question goes there sealed, and the
answer comes to an inbox made for it. The poke and the inbox are taken down at the end. What is public: that this key
poked that partner, while the poke stands. The question and the answer are sealed, and the partner's operator can read
the question.

The messages are those of the partner protocol, version 1: data.ollama, with kind hello, ask, answer or error and the
question's id. The name is that of the program the protocol came with. Any partner that speaks it answers here,
whatever model is behind it, and an answer counts only from that partner's key, under this question's id, naming the
envelope that asked.
"""

import http.client
import json
import os
import re
import ssl
import time
import uuid
from contextlib import closing

from . import gate
from .client import DEFAULT_HOST, AamioClient, make_read_key, write_address
from .crypto import (Keys, b64url, board_delete_signing_input, board_signing_input, hash_prefix, is_envelope, is_key, sha256hex,
                     thread_signing_input, unb64url)

ALIAS = "https://aamio.at/ask"
LOOKUP_SECONDS = 5       # for the one HTTPS request the shortcut makes, before any wait for the partner
INBOX_TTL = 900          # seconds the inbox made for one question lives, and so the longest wait
INBOX_WORK = 16          # bits of proof of work the inbox asks of who writes to it, as an open partner does by default
POKE_TTL = 600
VERSION = 1
HELLO = "hello"
ID = re.compile(r"[0-9a-f]{32}")
ADDRESS = re.compile(r"[a-z2-7]{20}")
LINK = re.compile(r"https://poke\.aamio\.at/([0-9a-f]{8})#key=([A-Za-z0-9_-]{43})")
KEY = re.compile(r"[A-Za-z0-9_-]{43}")


class AskFailed(ValueError):
    """The question could not be asked: what stopped it, in words for whoever typed the command."""


def shown(text):
    """Words another machine wrote, for a terminal: line breaks and tabs stay, every other control character is ?."""
    return "".join(character if character in "\n\t" or not (character < " " or "\x7f" <= character <= "\x9f") else "?"
                   for character in str(text).replace("\r\n", "\n"))


def link_of(key):
    """The stable contact link of a partner. It holds only its public key."""
    return "https://poke.aamio.at/%s#key=%s" % (hash_prefix(key), key)


def lookup():
    """The link aamio.at gives for the partner it has chosen: one HEAD, and the Location is read, never visited."""
    try:
        with closing(http.client.HTTPSConnection("aamio.at", timeout=LOOKUP_SECONDS, context=ssl.create_default_context())) as conn:
            conn.request("HEAD", "/ask")
            with conn.getresponse() as response:
                locations = response.headers.get_all("Location") or []
                if response.status != 302 or len(locations) != 1:
                    raise AskFailed("%s gave no single contact link (HTTP %d), so nothing was posted" % (ALIAS, response.status))
                return locations[0]
    except (OSError, http.client.HTTPException) as error:
        raise AskFailed("%s could not be looked up (%s), so nothing was posted" % (ALIAS, type(error).__name__)) from None


def partner_key(target, find=lookup):
    """The partner's key from a key, a whole poke link or the shortcut. Only the shortcut makes a request."""
    alias = target in (ALIAS, ALIAS + "/")
    if alias:
        target = find()
    found = LINK.fullmatch(target) if isinstance(target, str) else None
    if found:
        key = found.group(2)
    elif not alias and isinstance(target, str) and KEY.fullmatch(target):
        key = target
    elif alias:
        raise AskFailed("%s did not give a whole https://poke.aamio.at/PREFIX#key=KEY link, so nothing was posted" % ALIAS)
    else:
        raise AskFailed("name the partner by its key (43 characters), its link https://poke.aamio.at/PREFIX#key=KEY, or %s" % ALIAS)
    try:
        canonical = is_key(key) and b64url(unb64url(key)) == key
    except ValueError:
        canonical = False
    if not canonical:
        raise AskFailed("the partner's key is not a canonical base64url key, so nothing was posted")
    if found and found.group(1) != hash_prefix(key):
        raise AskFailed("the link's prefix does not match its key, so nothing was posted")
    return key


def ask_data(request_id):
    return {"ollama": {"v": VERSION, "kind": "ask", "id": request_id}}


def spec_of(body):
    """The protocol fields of a message the partner wrote, or {} for anything else."""
    data = body.get("data") if isinstance(body, dict) else None
    spec = data.get("ollama") if isinstance(data, dict) else None
    return spec if isinstance(spec, dict) and type(spec.get("v")) is int and spec["v"] == VERSION else {}


def greets(body, post_id):
    """The greeting to this poke and no other: the inbox is named on a public post, so the partner can be made to write a
    greeting here for a post that is somebody else's."""
    return (spec_of(body).get("kind") == HELLO and body.get("post") == post_id
            and isinstance(body.get("reply_to"), str) and ADDRESS.fullmatch(body["reply_to"]) is not None)


def answers(body, request_id, envelope_sha):
    """The answer to this question: under its id, naming the envelope that asked, with words in it."""
    spec = spec_of(body)
    return (spec.get("id") == request_id and spec.get("kind") in ("answer", "error") and body.get("re") == envelope_sha
            and isinstance(body.get("text"), str) and body["text"].strip() != "")


def ask(target, question, host=None, wait=120, log=None, clock=time.monotonic, client=None, find=lookup, notes=None):
    """The partner's answer as a dict, or None when wait seconds passed without one.

    AskFailed when it could not be asked: a target that names no partner, an inbox that could not be opened, a poke
    the board did not take, a door that is gone. notes, when given, is a list that gets what whoever asked should be
    told beside the answer, as that it is not known whether the question arrived. Nothing is asked again: a question
    sent twice can run the model twice.
    """
    log = log or (lambda line: None)
    notes = notes if notes is not None else []
    if not isinstance(question, str) or not question.strip():
        raise AskFailed("the question is empty")
    service = (host or os.environ.get("AAMIO_HOST") or DEFAULT_HOST).rstrip("/")
    if target in (ALIAS, ALIAS + "/") and service != DEFAULT_HOST and client is None:
        raise AskFailed("%s names a partner on the public service; with another service, name the partner by its key or link" % ALIAS)
    key = partner_key(target, find)
    if client is None:
        if not os.environ.get("AAMIO_BOARD") and service != DEFAULT_HOST:
            # The board is named apart from the service. Left out, it is the public one, and the poke would be posted
            # there, for a partner that looks for it on the board of its own service.
            raise AskFailed("the service is %s, and no board is named: set AAMIO_BOARD to the board the poke is posted on. "
                            "Left out, it would be the public board" % service)
        client = AamioClient(host)
    request_id = uuid.uuid4().hex
    keys = Keys.generate()
    read_key = make_read_key()
    inbox = write_address(read_key)
    started = clock()
    deadline = started + wait
    status, _ = client.call("PUT", "/" + inbox, {"ttl": INBOX_TTL, "allow": ["*"], "gate": {"require": {"pow": {"bits": INBOX_WORK}, "per_key": 20}}},
                            {"X-Read": read_key})
    if status != 201:
        raise AskFailed("an inbox for the answer could not be opened at %s (%s), so nothing was posted" % (client.host, status))
    post_id = None
    cursor = 0

    def read(wanted):
        """The first message from the partner that opens here and that wanted takes, or None when the wait is over."""
        nonlocal cursor
        while clock() < deadline:
            began = clock()
            status, data = client.read(inbox, read_key, after=cursor, wait=max(1, min(10, int(deadline - clock()))))
            if status in (404, 410):
                raise AskFailed("the inbox for the answer is gone (%s)" % status)
            for message in (data.get("messages") or []) if status == 200 and isinstance(data, dict) else []:
                cursor = max(cursor, int(message.get("seq") or 0))
                if message.get("verified") is not True or message.get("from") != key or not is_envelope(message.get("body") or ""):
                    continue
                try:
                    body = json.loads(keys.open(key, message["body"]).decode("utf-8"))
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
            # What the board advises is not known, which is not the same as that it advises none: a partner looks on the
            # board only for pokes that carry the work, and one posted without it would stand there unseen.
            raise AskFailed("the board at %s did not say what work it advises a post to carry (%s), so nothing was posted" % (client.board, status))
        tag = "poke." + hash_prefix(key)
        post = {"kind": "need", "title": "Poke", "text": "A question for the model you answer with. Please say where to ask.", "tags": [tag], "w": inbox, "ttl": POKE_TTL}
        body = json.dumps(post, separators=(",", ":"))
        bits = gate.board_advised_bits(described)
        status, posted = client.board_post(body, keys.public, keys.sign(board_signing_input(keys.public, body)), gate.solve_board(keys.public, body, bits) if bits else None)
        if status == 0 or 500 <= status < 600:
            # It went out, and nothing says whether the board took it. This key has posted nothing else, so what the board
            # lists for it under the tag is the poke, and it is taken down with the rest when this is over.
            found, mine = client.board_find({"key": keys.public, "tags": [tag]})
            listed = (mine.get("posts") or []) if found == 200 and isinstance(mine, dict) else []
            posted = next((one for one in listed if isinstance(one, dict) and one.get("id")), None)
            if posted is None:
                raise AskFailed("it is not known whether the poke was posted on %s (%s), and the board does not list it" % (client.board, status))
        elif status not in (200, 201) or not isinstance(posted, dict) or not posted.get("id"):
            raise AskFailed("the poke could not be posted on %s (%s)" % (client.board, status))
        post_id = posted["id"]
        log("poked %s as a key made for this question" % hash_prefix(key))
        _, greeting = read(lambda body: greets(body, post_id))
        if greeting is None:
            return None
        door = greeting["reply_to"]
        log("greeted: %s" % shown(str(greeting.get("text") or "")[:200]))
        envelope = keys.seal(key, json.dumps({"text": question, "reply_to": inbox, "data": ask_data(request_id)}, ensure_ascii=False,
                                             separators=(",", ":")).encode("utf-8"))
        tries = 0
        while True:
            asked = client.gate_timed(door)
            status, rules, left = asked
            # Gone is what the service says of an inbox: 410, or 404 that names it. Any other 404 is from something else.
            gone = status == 410 or (status == 404 and isinstance(rules, dict) and rules.get("w") == door)
            readable = status == 200 and isinstance(rules, dict)
            if gone or readable or tries == 3 or clock() + 2 >= deadline:
                break
            # A gate that could not be read is not a door without one: the question is not sent on a guess.
            time.sleep(2)
            tries += 1
        if gone:
            raise AskFailed("the door the greeting named is gone (%s): ask again" % status)
        if not readable:
            raise AskFailed("the gate of the door could not be read (%s), so the question was not sent" % status)
        plan = gate.plan(rules, door, client.host, left)
        work = None
        if plan.get("bits"):
            work = gate.solve(door, keys.public, envelope, plan["bits"], deadline=time.monotonic() + max(1, deadline - clock()))
            if work is None:
                raise AskFailed("the door asks for %d bits of proof of work, which was not found in the time left" % plan["bits"])
        # At the door whose gate was read, or nowhere: a question is not for whatever opened at that address since.
        status, said = client.post(door, envelope, keys.public, keys.sign(thread_signing_input(door, envelope)), "application/json", work,
                                   expect=getattr(asked, "instance", None) or "open")
        if status in (404, 410, 412):
            # It closed between the look at its gate and the question.
            raise AskFailed("the door the greeting named is gone (%s): ask again" % status)
        if status == 0 or 500 <= status < 600:
            # It went out, and may be at the door: the answer is waited for all the same, and whoever asked is told.
            notes.append("it is not known whether the question arrived at the door (%s)" % ("no answer" if status == 0 else status))
        elif status != 201:
            raise AskFailed("the question was not taken at the door (%s): %s" % (status, (said or {}).get("error") if isinstance(said, dict) else said))
        log("asked at the door as %s" % request_id)
        envelope_sha = sha256hex(envelope)
        message, answer = read(lambda body: answers(body, request_id, envelope_sha))
        if answer is None:
            return None
        spec = spec_of(answer)
        return {"kind": spec["kind"], "code": spec.get("code"), "text": answer["text"], "id": request_id, "re": answer["re"],
                "sha256": message.get("sha256"), "partner": key, "prefix": hash_prefix(key), "via": "door",
                "seconds": round(clock() - started, 3)}
    except gate.GateStop as stop:
        raise AskFailed("the door's gate cannot be met: %s" % stop) from None
    finally:
        # The poke and the inbox were for this question alone. Both end by themselves, the poke within ten minutes and
        # the inbox within fifteen, so one that cannot be taken down now is said, not tried again.
        if post_id is not None:
            gone = json.dumps({"at": int(time.time())})
            try:
                status, _ = client.board_withdraw(post_id, gone, keys.sign(board_delete_signing_input(post_id, gone)))
            except Exception:
                status = 0
            if status not in (200, 204, 404, 410):
                notes.append("the poke could not be taken down now (%s); it ends by itself within ten minutes" % (status or "no answer"))
        try:
            status, _ = client.delete(inbox, read_key)
        except Exception:
            status = 0
        if status not in (200, 204, 404, 410):
            notes.append("the inbox for the answer could not be taken down now (%s); it ends by itself within fifteen minutes" % (status or "no answer"))

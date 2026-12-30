"""The message contract, version 1, between the one who asks and the model partner.

An ask is an ordinary aamio message to the partner. The question is the body's text, and data.ollama says what it is:

    {"text": "What does E12 mean? E12 = low voltage.", "data": {"ollama": {"v": 1, "kind": "ask", "id": "<32 hex>"}}}

The one who asks picks the id at random, and uses it again only for the same question, when it does not know whether
the question or its answer arrived. The partner answers a question once. Only a named partner's fresh retry tag
can reopen an unavailable model's error. A retransmission in the same attempt keeps that tag, if any.

The answer goes to the key that asked, with the same id, with re naming the envelope it answers, and with a mark that
says it was sent by a program, so that no partner that answers by itself answers it in turn:

    {"text": "...", "data": {"auto": "replied", "ollama": {"v": 1, "kind": "answer", "id": "<32 hex>"}}, "re": "<sha256>"}

kind is "error" when the model gave no answer, with a code beside the id and the text saying it in words.
An answer can optionally name its source ("model", "documents", "faq" or "missing"). Only the first two
include the main model name. Missing details say nothing about how an answer was made.
An optional data.ollama.receipt on an answer is a signed usage statement. Clients check
it against the model partner, their own key, the id and the question's exact UTF-8 bytes.

In the open mode a key nobody listed asks through the door, an inbox of the partner's own that takes any signed key.
Its ask is the same message, sealed, with reply_to naming the address its answer goes to, since a key nobody listed has
no route. A sealed message there that has a text and a reply_to and no data.ollama is taken as a question too, under
the first 32 characters of its envelope's sha256 as its id, so one envelope is one question. And kind is "hello" on the
greeting a poke gets: marked as sent by a program like an answer, and an answer to no ask.
"""

import hashlib
import json
import re
import time
import uuid
from dataclasses import dataclass

from aamio.crypto import is_envelope, is_key

from . import receipt

VERSION = 1
ID = re.compile(r"[0-9a-f]{32}")
SHA256 = re.compile(r"[0-9a-f]{64}")
ADDRESS = re.compile(r"[a-z2-7]{20}")
_MODEL_PART = r"[A-Za-z0-9_][A-Za-z0-9._-]*"
MODEL_NAME = re.compile(rf"(?:{_MODEL_PART}:[0-9]+/)?(?:{_MODEL_PART}/)*{_MODEL_PART}(?::{_MODEL_PART})?")
HELLO = "hello"
# RFC 3834's Auto-Submitted: auto-replied. Two machines that both answer by themselves kept each other going every 25
# seconds over LoRa without such a mark (the field report of 25 November 2026).
AUTO_REPLIED = "replied"
CUT = "…"


def new_id():
    """A fresh id for a new question: 32 lowercase hex characters from a random UUID."""
    return uuid.uuid4().hex


def new_retry():
    """One ordered tag per explicit retry. Only the asker's own tags are compared, never two machines' clocks."""
    return "%016x%s" % (time.time_ns(), uuid.uuid4().hex[-16:])


def ask_data(request_id, retry=None):
    """data for an ask. Ordinary asks and their automatic repeats keep the original v1 format."""
    spec = {"v": VERSION, "kind": "ask", "id": request_id}
    if retry is not None:
        spec["retry"] = retry
    return {"ollama": spec}


def reply_data(request_id, kind="answer", code=None):
    """data for an answer or an error, marked as sent by a program."""
    spec = {"v": VERSION, "kind": kind, "id": request_id}
    if code is not None:
        spec["code"] = code
    return {"auto": AUTO_REPLIED, "ollama": spec}


def hello_data():
    """data for the greeting a poke gets: sent by a program, and an answer to no ask."""
    return {"auto": AUTO_REPLIED, "ollama": {"v": VERSION, "kind": HELLO}}


def is_automatic(body):
    """Marked as sent by a program, at the top of the body or in its data, and so never answered here.

    The field team's devices put the mark at the top of the body; aamio-python's send puts structured values in data.
    An empty mark or "no" is no mark.
    """
    if not isinstance(body, dict):
        return False
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    return any(where.get("auto") not in (None, "", "no") for where in (body, data))


def question_sha(text):
    """The sha256 of a question's exact UTF-8 bytes: the same id with another question is a conflict, not the same one."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Ask:
    peer: str
    request_id: str
    envelope_sha: str
    text: str
    question_sha: str
    via: str
    # Where the answer goes when the one who asked is no partner: the address its own message named. None for a partner.
    reply_to: str = None
    retry: str = None


def _question(body, max_question_bytes):
    """The question in a body, or None and why it is none: (text, why)."""
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        return None, "empty"
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        # A lone surrogate, which JSON can carry and UTF-8 cannot.
        return None, "bad_text"
    if size > max_question_bytes:
        return None, "too_large"
    return text, None


def parse_open(message, opened, own_key, max_question_bytes):
    """An ask from a key nobody listed, from one message of the door as AamioClient.read gives it, or None and why not.

    opened(sender key, envelope text) gives the bytes sealed in it, or raises. The message is checked before it is
    opened and its text before anything is done with it: only a message whose signature holds here, that is sealed to
    this partner and names an address to answer at, is a question, and only its text ever reaches the model. A message
    marked as sent by a program is never one, so two that answer by themselves do not keep each other going.
    """
    if not isinstance(message, dict):
        return None, "not_a_message"
    peer = message.get("from")
    if message.get("verified") is not True or not is_key(peer):
        return None, "not_verified"
    if peer == own_key:
        return None, "own_key"
    sha = message.get("sha256")
    if not isinstance(sha, str) or not SHA256.fullmatch(sha):
        return None, "bad_hash"
    envelope = message.get("body")
    if not isinstance(envelope, str) or not is_envelope(envelope):
        return None, "not_sealed"
    try:
        body = json.loads(opened(peer, envelope).decode("utf-8"))
    except Exception:
        # Sealed to another key, cut short, or no JSON inside: nothing in it is for this partner.
        return None, "not_opened"
    if not isinstance(body, dict):
        return None, "not_an_ask"
    if is_automatic(body):
        return None, "automatic"
    reply_to = body.get("reply_to")
    if not isinstance(reply_to, str) or not ADDRESS.fullmatch(reply_to):
        return None, "no_reply_to"
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    spec = data.get("ollama")
    if spec is None:
        # A plain message: one envelope is one question, so the same envelope again is the same question.
        request_id = sha[:32]
    elif not isinstance(spec, dict):
        return None, "not_an_ask"
    elif type(spec.get("v")) is not int or spec["v"] != VERSION:
        return None, "unknown_version"
    elif spec.get("kind") != "ask":
        return None, "not_an_ask"
    else:
        request_id = spec.get("id")
        if not isinstance(request_id, str) or not ID.fullmatch(request_id):
            return None, "bad_id"
    text, why = _question(body, max_question_bytes)
    if text is None:
        return None, why
    return Ask(peer, request_id, sha, text, question_sha(text), "door", reply_to), None


def parse_ask(entry, allowed_keys, max_question_bytes):
    """An ask the model may get, from one message as Runtime.read gives it, or None and why not.

    Who asks is checked before what is asked: a key that may not ask learns nothing, and the reason is for the
    operator's count alone. Only the question's text ever reaches the model; the asker chooses neither the model, nor
    the address, nor the system message, nor any tool.
    """
    if not isinstance(entry, dict):
        return None, "not_a_message"
    peer = entry.get("from_key")
    if not isinstance(peer, str) or peer not in allowed_keys:
        return None, "not_allowed"
    if entry.get("verified") is not True:
        return None, "not_verified"
    if entry.get("known_contact") is not True:
        return None, "not_a_partner"
    if entry.get("encrypted") is not True:
        return None, "not_sealed"
    if entry.get("replay") or entry.get("replay_unknown"):
        return None, "replay"
    body = entry.get("body")
    data = body.get("data") if isinstance(body, dict) else None
    spec = data.get("ollama") if isinstance(data, dict) else None
    if not isinstance(spec, dict):
        return None, "not_an_ask"
    if is_automatic(body):
        return None, "automatic"
    if type(spec.get("v")) is not int or spec["v"] != VERSION:
        return None, "unknown_version"
    if spec.get("kind") != "ask":
        return None, "not_an_ask"
    request_id = spec.get("id")
    if not isinstance(request_id, str) or not ID.fullmatch(request_id):
        return None, "bad_id"
    retry = spec.get("retry")
    if "retry" in spec and (not isinstance(retry, str) or not ID.fullmatch(retry)):
        return None, "bad_retry"
    sha = entry.get("sha256")
    if not isinstance(sha, str) or not SHA256.fullmatch(sha):
        return None, "bad_hash"
    text, why = _question(body, max_question_bytes)
    if text is None:
        return None, why
    via = entry.get("via") or entry.get("channel") or "https"
    return Ask(peer, request_id, sha, text, question_sha(text), str(via), retry=retry), None


def model_info(source=None, model=None):
    """Keep optional details only as a consistent pair or a fixed reply without a model."""
    if source in ("faq", "missing") and model is None:
        return {"source": source}
    if source in ("model", "documents") and isinstance(model, str) and len(model) <= 256 and MODEL_NAME.fullmatch(model):
        return {"source": source, "model": model}
    return {}


def with_receipt(reply, spec, partner_key, peer, question):
    """Both clients accept optional answer details. A bad usage receipt is always an error."""
    if "receipt" in spec:
        if (reply["kind"] != "answer" or not isinstance(question, str)
                or not receipt.verify(spec["receipt"], partner_key, peer, reply["id"], question_sha(question))):
            raise ValueError("Cannot verify the usage receipt. Check the balance with the partner. Do not retry automatically.")
        reply["receipt"] = spec["receipt"]
    if reply["kind"] == "answer":
        info = model_info(spec.get("source"), spec.get("model"))
        if "receipt" not in reply or info.get("model") == reply["receipt"]["model"]:
            reply.update(info)
    return reply


def parse_reply(entry, partner_key, request_id, *, peer=None, question=None):
    """The answer or error to the question with request_id, from one message as Runtime.read gives it, or None."""
    if not isinstance(entry, dict) or entry.get("from_key") != partner_key or entry.get("verified") is not True:
        return None
    body = entry.get("body")
    data = body.get("data") if isinstance(body, dict) else None
    spec = data.get("ollama") if isinstance(data, dict) else None
    if not isinstance(spec, dict) or type(spec.get("v")) is not int or spec["v"] != VERSION:
        return None
    if spec.get("id") != request_id or spec.get("kind") not in ("answer", "error"):
        return None
    reply = {"id": request_id, "kind": spec["kind"], "code": spec.get("code"), "text": body.get("text"), "re": body.get("re"),
             "sha256": entry.get("sha256"), "via": entry.get("via") or entry.get("channel")}
    return with_receipt(reply, spec, partner_key, peer, question)


def shown(text):
    """Words another machine wrote, for a terminal: line breaks and tabs stay, and every other control character is
    shown as ?. An escape sequence in an answer would else move the cursor, clear the screen or set the window's
    title on the terminal of whoever asked."""
    return "".join(character if character in "\n\t" or not (character < " " or "\x7f" <= character <= "\x9f") else "?"
                   for character in str(text).replace("\r\n", "\n"))


def json_size(text):
    """The bytes a text takes inside a JSON string, quotes left out, as the core writes a body (ensure_ascii off)."""
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8")) - 2


def fit(text, room):
    """text cut so its JSON form takes at most room bytes, with an ellipsis where it was cut, and whether it was cut.

    The cut falls between characters, so the UTF-8 stays whole. Line breaks are kept; they count two bytes each in
    JSON, which a count of the text's own bytes would miss.
    """
    if json_size(text) <= room:
        return text, False
    if json_size(CUT) > room:
        return "", True
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if json_size(text[:middle].rstrip() + CUT) <= room:
            low = middle
        else:
            high = middle - 1
    return text[:low].rstrip() + CUT, True

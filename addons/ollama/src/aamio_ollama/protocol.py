"""The message contract, version 1, between the one who asks and the model partner.

An ask is an ordinary aamio message to the partner. The question is the body's text, and data.ollama says what it is:

    {"text": "What does E12 mean? E12 = low voltage.", "data": {"ollama": {"v": 1, "kind": "ask", "id": "<32 hex>"}}}

The one who asks picks the id at random, and uses it again only for the same question, when it does not know whether
the question or its answer arrived. The partner answers a question once: the same id again gets the answer already
made, without the model being asked again.

The answer goes to the key that asked, with the same id, with re naming the envelope it answers, and with a mark that
says it was sent by a program, so that no partner that answers by itself answers it in turn:

    {"text": "...", "data": {"auto": "replied", "ollama": {"v": 1, "kind": "answer", "id": "<32 hex>"}}, "re": "<sha256>"}

kind is "error" when the model gave no answer, with a code beside the id and the text saying it in words.
"""

import hashlib
import json
import re
import uuid
from dataclasses import dataclass

VERSION = 1
ID = re.compile(r"[0-9a-f]{32}")
SHA256 = re.compile(r"[0-9a-f]{64}")
# RFC 3834's Auto-Submitted: auto-replied. Two machines that both answer by themselves kept each other going every 25
# seconds over LoRa without such a mark (the field report of 25 November 2026).
AUTO_REPLIED = "replied"
CUT = "…"


def new_id():
    """A fresh id for a new question: 32 lowercase hex characters from a random UUID."""
    return uuid.uuid4().hex


def ask_data(request_id):
    """data for an ask."""
    return {"ollama": {"v": VERSION, "kind": "ask", "id": request_id}}


def reply_data(request_id, kind="answer", code=None):
    """data for an answer or an error, marked as sent by a program."""
    spec = {"v": VERSION, "kind": kind, "id": request_id}
    if code is not None:
        spec["code"] = code
    return {"auto": AUTO_REPLIED, "ollama": spec}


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
    sha = entry.get("sha256")
    if not isinstance(sha, str) or not SHA256.fullmatch(sha):
        return None, "bad_hash"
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
    via = entry.get("via") or entry.get("channel") or "https"
    return Ask(peer, request_id, sha, text, question_sha(text), str(via)), None


def parse_reply(entry, partner_key, request_id):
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
    return {"id": request_id, "kind": spec["kind"], "code": spec.get("code"), "text": body.get("text"), "re": body.get("re"),
            "sha256": entry.get("sha256"), "via": entry.get("via") or entry.get("channel")}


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

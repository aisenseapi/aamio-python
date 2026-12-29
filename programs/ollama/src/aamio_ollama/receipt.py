"""A model partner's signed statement about usage, distinct from a transport receipt.

The signature covers the exact question hash, both keys, the request id, the model,
counts and balances at settlement. It does not attest delivery or independently
measure the work of the model. Keep the receipt private, like the question.
"""

import json
import re

from aamio.crypto import b64url, is_key, unb64url, verify as verify_signature


DOMAIN = "aamio-ollama-usage-v1\n"
_USAGE = {"model", "input_tokens", "output_tokens", "input_remaining", "output_remaining", "at"}
_FIELDS = _USAGE | {"v", "partner", "peer", "id", "question_sha"}


def _key(value):
    return is_key(value) and b64url(unb64url(value)) == value


def _number(value):
    # Exact in clients reading JSON numbers as IEEE 754 doubles. Booleans do not count.
    return type(value) is int and 0 <= value <= 2**53 - 1


def _valid(body):
    if body.keys() != _FIELDS or type(body["v"]) is not int or body["v"] != 1:
        return False
    if not _key(body["partner"]) or not _key(body["peer"]):
        return False
    for name, size in (("id", 32), ("question_sha", 64)):
        value = body[name]
        if not isinstance(value, str) or len(value) != size or not re.fullmatch("[0-9a-f]+", value):
            return False
    model = body["model"]
    if (not isinstance(model, str) or len(model) > 256 or not model.strip() or not model.isprintable()
            or len(model.encode("utf-8")) > 256):
        return False
    return (all(_number(body[k]) for k in ("input_tokens", "output_tokens", "at"))
            and all(body[k] is None or _number(body[k]) for k in ("input_remaining", "output_remaining")))


def _message(body):
    return DOMAIN + json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def issue(keys, peer, request_id, question_sha, usage):
    """Issue once at settlement. Resending the answer reuses this exact receipt."""
    if not isinstance(usage, dict) or usage.keys() != _USAGE:
        raise ValueError("invalid usage fields")
    body = {"v": 1, "partner": keys.public, "peer": peer, "id": request_id, "question_sha": question_sha, **usage}
    if not _valid(body):
        raise ValueError("invalid usage receipt")
    return {**body, "signature": keys.sign(_message(body))}


def verify(receipt, partner_key, peer, request_id, question_sha):
    """Check the partner's signature and bind it to the caller's independently known request."""
    if not isinstance(receipt, dict) or receipt.keys() != _FIELDS | {"signature"}:
        return False
    body = receipt.copy()
    signature = body.pop("signature")
    if not _valid(body) or (body["partner"], body["peer"], body["id"], body["question_sha"]) != (
            partner_key, peer, request_id, question_sha):
        return False
    if not isinstance(signature, str) or not re.fullmatch("[A-Za-z0-9_-]{86}", signature):
        return False
    return b64url(unb64url(signature)) == signature and verify_signature(partner_key, _message(body), signature)

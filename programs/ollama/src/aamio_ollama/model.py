"""The local Ollama: one chat call, and the list of models it has.

Only 127.0.0.1 is ever asked, on the port the operator set, with http.client, which follows no redirect. Everything in
the call but the question comes from the operator's configuration. Each failure has a code and says whether trying
again later can help, so the worker can tell a model that is still loading from one that is not there.

A loopback address says where Ollama listens, not where it runs a model: Ollama can hand a model to its cloud. So
before each question /api/show must say that the model's weights are on this machine. A model Ollama runs in its
cloud is never asked, and neither is one it says nothing local of. OLLAMA_NO_CLOUD=1 on the Ollama server refuses
cloud models there as well (see the README).
"""

import http.client
import json

HOST = "127.0.0.1"
# Far above an answer of a few hundred tokens, and a bound on what a wrong server can make this read.
READ_LIMIT = 1 << 20
# What /api/show says of a model that Ollama runs elsewhere, as Ollama 0.40 names it.
REMOTE_FIELDS = ("remote_host", "remote_model")
# The formats of weights Ollama keeps on disk. A model without one of them has nothing to run here.
LOCAL_FORMATS = ("gguf", "safetensors")
# Asking where a model runs reads its manifest, not its weights: a few seconds at most.
SHOW_TIMEOUT = 15


class ModelError(Exception):
    """Why the model gave no answer: a code, the words, and whether trying again later can help."""

    def __init__(self, code, message, retryable):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


def _call(port, method, path, payload, timeout):
    """status and body of one request to Ollama on loopback."""
    connection = http.client.HTTPConnection(HOST, port, timeout=timeout)
    try:
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json"} if body is not None else {}
        connection.request(method, path, body, headers)
        response = connection.getresponse()
        return response.status, response.read(READ_LIMIT + 1)
    except TimeoutError:
        # Waited the whole timeout for the next bytes: a model that is slow on this question is likely slow again.
        raise ModelError("timeout", "Ollama on %s:%d gave no answer within %s seconds" % (HOST, port, timeout), True) from None
    except (OSError, http.client.HTTPException) as error:
        raise ModelError("unreachable", "Ollama on %s:%d could not be reached: %s" % (HOST, port, error.__class__.__name__), True) from None
    finally:
        connection.close()


def _json(raw, what):
    if len(raw) > READ_LIMIT:
        raise ModelError("too_large", "%s from Ollama is over %d bytes" % (what, READ_LIMIT), False)
    try:
        return json.loads(raw)
    except ValueError:
        raise ModelError("invalid", "%s from Ollama is not JSON" % what, True) from None


def _elsewhere(result):
    """Where Ollama says it runs the model, when that is not this machine, or None."""
    if not isinstance(result, dict):
        return None
    named = [result.get(field) for field in REMOTE_FIELDS if result.get(field)]
    return str(named[0]) if named else None


def where(port, model, timeout=SHOW_TIMEOUT):
    """None when Ollama says the model's weights are on this machine, or ModelError with why a question would not stay."""
    status, raw = _call(port, "POST", "/api/show", {"model": model}, timeout)
    if status == 404:
        raise ModelError("no_model", "Ollama has no model named %s" % model, False)
    if status != 200:
        raise ModelError("http_%d" % status, "Ollama answered HTTP %d when asked about the model %s" % (status, model),
                         status >= 500 or status == 429)
    info = _json(raw, "what Ollama says about the model")
    remote = _elsewhere(info)
    if remote is not None:
        raise ModelError("cloud", "Ollama runs %s in its cloud (%s), so a question would leave this machine" % (model, remote), False)
    details = info.get("details") if isinstance(info, dict) else None
    weights = details.get("format") if isinstance(details, dict) else None
    if weights not in LOCAL_FORMATS:
        raise ModelError("not_local", "Ollama does not say that %s has its weights on this machine (format %s)"
                         % (model, weights if isinstance(weights, str) and weights else "none"), False)
    return None


def chat(port, model, system, question, timeout, num_predict, temperature, keep_alive):
    """The model's answer to one question, without the streaming, or ModelError.

    The question goes only to a model whose weights Ollama says are on this machine, asked again each time.
    """
    where(port, model, min(timeout, SHOW_TIMEOUT))
    messages = [{"role": "system", "content": system}] if system else []
    messages.append({"role": "user", "content": question})
    payload = {"model": model, "stream": False, "keep_alive": keep_alive, "messages": messages,
               "options": {"num_predict": num_predict, "temperature": temperature}}
    status, raw = _call(port, "POST", "/api/chat", payload, timeout)
    if status == 404:
        raise ModelError("no_model", "Ollama has no model named %s" % model, False)
    if status != 200:
        # 5xx and 429 are the server's state, which can change; 4xx is the request, which will not.
        raise ModelError("http_%d" % status, "Ollama answered HTTP %d" % status, status >= 500 or status == 429)
    result = _json(raw, "the answer")
    remote = _elsewhere(result)
    if remote is not None:
        # The model changed between the two calls: this question has left, and an answer from elsewhere is not used.
        raise ModelError("cloud", "Ollama answered from its cloud (%s), not from this machine" % remote, False)
    message = result.get("message") if isinstance(result, dict) else None
    if not isinstance(message, dict) or result.get("done") is not True:
        raise ModelError("incomplete", "the answer from Ollama is not a finished message", True)
    content = message.get("content")
    if message.get("role") != "assistant" or not isinstance(content, str) or not content.strip():
        raise ModelError("empty", "the model gave no text", True)
    return content.strip()


def installed(port, timeout=5):
    """The names of the models Ollama has, as /api/tags lists them, or ModelError."""
    status, raw = _call(port, "GET", "/api/tags", None, timeout)
    if status != 200:
        raise ModelError("http_%d" % status, "Ollama answered HTTP %d to the list of models" % status, True)
    result = _json(raw, "the list of models")
    models = result.get("models") if isinstance(result, dict) else None
    if not isinstance(models, list):
        raise ModelError("invalid", "the list of models from Ollama has no models", True)
    names = []
    for item in models:
        name = item.get("name") if isinstance(item, dict) else None
        if isinstance(name, str) and name:
            names.append(name)
    return names

"""The local Ollama: one chat call, and the list of models it has.

Only 127.0.0.1 is ever asked, on the port the operator set, with http.client, which follows no redirect. Everything in
the call but the question comes from the operator's configuration. Each failure has a code and says whether trying
again later can help, so the worker can tell a model that is still loading from one that is not there.

A loopback address says where Ollama listens, not where it runs a model: Ollama can hand a model to its cloud. So
before each question /api/show must say that the model's weights are on this machine. A model Ollama runs in its
cloud is never asked, and neither is one it says nothing local of. OLLAMA_NO_CLOUD=1 on the Ollama server refuses
cloud models there as well (see the README).
"""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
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


@dataclass
class Usage:
    """The configured answer model's counts and the known cost of helpers, without any text."""
    models: tuple[str, ...] = ()
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    calls: int = 0
    internal_input: int = 0
    internal_output: int = 0
    output_limit: int | None = None
    local_notice: bool = False
    started: bool = False
    _helper: bool = False

    @contextmanager
    def track(self):
        """Enter inside the generation thread. The queue owner keeps this record even on failure."""
        token = _usage.set(self)
        try:
            yield self
        finally:
            _usage.reset(token)


_usage = ContextVar("ollama_usage", default=None)
_answer_info = ContextVar("ollama_answer_info", default=None)


@contextmanager
def answer_info():
    """Capture the origin of one completed reply without enabling metering."""
    info = {}
    token = _answer_info.set(info)
    try:
        yield info
    finally:
        _answer_info.reset(token)


def generated(text, name, *, documents):
    """Record only the final answer profile, after any routing, helpers and fallback."""
    info = _answer_info.get()
    if info is not None:
        info.update(source="documents" if documents else "model", model=name)
    return text


def meter(models=(), output_limit=None):
    return Usage(tuple(models), output_limit=output_limit).track()


def require_allowed(name):
    usage = _usage.get()
    if usage is not None and usage.models and name not in usage.models:
        raise ModelError("model_denied", "This model is not available to this partner", False)


def knowledge_miss(text):
    """An operator's fixed no-match notice is not a generated answer."""
    info = _answer_info.get()
    if info is not None:
        info["source"] = "missing"
    usage = _usage.get()
    if usage is not None:
        usage.local_notice = True
    return text


def reject_metered_cut():
    if _usage.get() is not None:
        raise ModelError("incomplete", "The model's answer exceeds the configured byte limit", False)


@contextmanager
def generation_stage(stage):
    """Language steps use ordinary chat. Never substitute a translation's counts for the answer's."""
    usage = _usage.get()
    if usage is None:
        yield
        return
    previous, usage._helper = usage._helper, bool(stage)
    try:
        yield
    finally:
        usage._helper = previous


def _counter(value):
    # A malformed or missing count is unknown. In particular, JSON false isn't a free generation.
    return value if type(value) is int and 0 <= value < 2**31 else None


def record_usage(name, result, *, internal=False):
    usage = _usage.get()
    if usage is None:
        return
    incoming = _counter(result.get("prompt_eval_count"))
    outgoing = _counter(result.get("eval_count"))
    usage.calls += 1
    if internal or usage._helper:
        usage.internal_input += incoming or 0
        usage.internal_output += outgoing or 0
    else:
        usage.started = True
        usage.model = name
        usage.input_tokens = incoming
        usage.output_tokens = outgoing


class ModelError(Exception):
    """Why the model gave no answer: a code, the words, whether trying again later can help, and for an answer the
    model did not finish, the part of it that came."""

    def __init__(self, code, message, retryable, partial=None, *, max_answer_bytes=None):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.partial = partial
        self.max_answer_bytes = max_answer_bytes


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


def where(port, model, timeout=SHOW_TIMEOUT, *, think=None):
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
    if think is not None:
        thinking = info.get("thinking")
        values = thinking.get("values") if isinstance(thinking, dict) else None
        if not isinstance(think, bool) or not isinstance(values, list) or not any(value is think for value in values):
            raise ModelError("unsupported_think", "Ollama does not advertise think=%s for %s. Remove think or choose a supported value."
                             % (str(think).lower(), model), False)
    return None


def chat(port, model, system, question, timeout, num_predict, temperature, keep_alive, *, think=None):
    """The model's answer to one question, without the streaming, or ModelError.

    The question goes only to a model whose weights Ollama says are on this machine, asked again each time.
    """
    require_allowed(model)
    where(port, model, min(timeout, SHOW_TIMEOUT), think=think)
    return _chat_verified(port, model, system, question, timeout, num_predict, temperature, keep_alive, think=think)


def _tag(name):
    """Only the omitted default tag is interchangeable. Keep registry, namespace and explicit tags."""
    return name if ":" in name.rsplit("/", 1)[-1] else name + ":latest"


def _chat_verified(port, model, system, question, timeout, num_predict, temperature, keep_alive, *, think=None):
    """Called immediately after checking the exact local endpoint, model and thinking mode."""
    usage = _usage.get()
    # The balance and not the configuration sets the limit, so an answer cut there needs a top-up.
    short = usage is not None and not usage._helper and usage.output_limit is not None and usage.output_limit < num_predict
    if short:
        num_predict = usage.output_limit
    messages = [{"role": "system", "content": system}] if system else []
    messages.append({"role": "user", "content": question})
    payload = {"model": model, "stream": False, "keep_alive": keep_alive, "messages": messages,
               "options": {"num_predict": num_predict, "temperature": temperature}}
    if think is not None:
        payload["think"] = think
    # Count a main generation even when its answer is later rejected or lost to a timeout.
    # A failed /show, an explicit HTTP refusal or a language helper alone spends no question.
    main = usage is not None and not usage._helper
    try:
        status, raw = _call(port, "POST", "/api/chat", payload, timeout)
    except ModelError as error:
        if main and error.code == "timeout":
            usage.started = True
        raise
    if status == 404:
        raise ModelError("no_model", "Ollama has no model named %s" % model, False)
    if status != 200:
        # 5xx and 429 are the server's state, which can change; 4xx is the request, which will not.
        raise ModelError("http_%d" % status, "Ollama answered HTTP %d" % status, status >= 500 or status == 429)
    if main:
        usage.started = True
    result = _json(raw, "the answer")
    remote = _elsewhere(result)
    if remote is not None:
        # The model changed between the two calls: this question has left, and an answer from elsewhere is not used.
        raise ModelError("cloud", "Ollama answered from its cloud (%s), not from this machine" % remote, False)
    if isinstance(result, dict) and "model" in result:
        reported = result["model"]
        if not isinstance(reported, str) or not reported or _tag(reported) != _tag(model):
            raise ModelError("invalid", "Ollama reported a different model for this answer", False)
    message = result.get("message") if isinstance(result, dict) else None
    if not isinstance(message, dict) or result.get("done") is not True:
        raise ModelError("incomplete", "the answer from Ollama is not a finished message", True)
    cut = result.get("done_reason") == "length"
    if cut and short:
        raise ModelError("meter_exhausted", "the output balance ended before the answer did", False)
    content = message.get("content")
    if message.get("role") != "assistant" or not isinstance(content, str) or not content.strip():
        if cut:
            raise ModelError("incomplete", "the model reached its limit before it gave any text", False)
        raise ModelError("empty", "the model gave no text", True)
    # JSON can contain unpaired surrogates. Reject them before the queue tries to save the answer.
    try:
        content.encode("utf-8")
    except UnicodeEncodeError:
        raise ModelError("invalid", "the answer from Ollama is not valid UTF-8 text", False) from None
    if cut:
        # The part that came goes to the asker, marked as cut and still as an error with code incomplete, so no
        # agent takes it for a whole answer. It is not asked again: the same question meets the same limit.
        raise ModelError("incomplete", "the model reached its limit before finishing the answer", False, partial=content.strip())
    record_usage(model, result)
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

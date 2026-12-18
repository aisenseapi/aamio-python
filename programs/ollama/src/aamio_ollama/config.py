"""The operator's configuration, from a TOML file.

Every key is checked for its type and range, and a key this version does not know is refused rather than ignored, so a
misspelt limit never quietly falls back to its default. Every problem is said at once.
"""

import os
import tomllib
from dataclasses import dataclass

from aamio.crypto import is_key

DEFAULT_SYSTEM = "Answer briefly and correctly, in the language of the question, from what the question says."
# What a key that pokes this partner is told, in the open mode. It says what answers and how to ask, and nothing else.
DEFAULT_GREETING = ("This is a small language model that answers over aamio. Write your question to the address in "
                    "reply_to, sealed to the key that signed this message. Each question stands on its own.")


@dataclass(frozen=True)
class Config:
    home: str
    model: str
    allowed_keys: tuple
    allow_https: bool = False
    host: str = None
    # The board pokes are asked for at. Left out, it is AAMIO_BOARD or the public board, as for every aamio client.
    board: str = None
    system: str = DEFAULT_SYSTEM
    ollama_port: int = 11434
    model_timeout: int = 120
    model_tries: int = 2
    num_predict: int = 160
    temperature: float = 0.2
    keep_alive: str | int = -1
    max_question_bytes: int = 4096
    max_answer_bytes: int = 2000
    max_pending: int = 16
    max_pending_per_peer: int = 2
    send_wait: int = 30
    resend_not_stored: int = 2
    resend_gap: int = 30
    keep_hours: int = 48
    # The open mode: keys nobody listed may ask, through an inbox of this partner's own, the door. Their answers go
    # over the aamio service, which is what open says. allow_https is about partners, and stays theirs: a partner
    # with no transport is answered over the service only when that says so.
    open: bool = False
    open_daily_per_key: int = 30
    open_daily_total: int = 1000
    open_gate_bits: int = 16
    open_work_bits: int = 16
    poke: bool = False
    poke_greeting: str = DEFAULT_GREETING
    # None leaves the model's own setting alone. False must survive JSON encoding.
    think: bool | None = None
    model_parallel: int = 1

    @property
    def jobs_path(self):
        """The queue lives in the home, beside what aamio keeps there, and is as private as the home."""
        return os.path.join(self.home, "ollama", "jobs.sqlite3")


class ConfigError(ValueError):
    def __init__(self, path, problems):
        super().__init__("%s: %s" % (path, "; ".join(problems)))
        self.path = path
        self.problems = problems


# name: (type, low, high). bool is checked apart, since True is an int in Python.
NUMBERS = {
    "ollama_port": (int, 1, 65535),
    "model_timeout": (int, 1, 3600),
    "model_tries": (int, 1, 5),
    "model_parallel": (int, 1, 32),
    "num_predict": (int, 1, 8192),
    "temperature": (float, 0.0, 2.0),
    "max_question_bytes": (int, 1, 65536),
    "max_answer_bytes": (int, 16, 65000),
    "max_pending": (int, 1, 1000),
    "max_pending_per_peer": (int, 1, 1000),
    "send_wait": (int, 1, 600),
    "resend_not_stored": (int, 0, 10),
    "resend_gap": (int, 0, 3600),
    "keep_hours": (int, 1, 8760),
    "open_daily_per_key": (int, 1, 100000),
    "open_daily_total": (int, 1, 10000000),
    # Proof of work in bits: what the door asks of one who writes, and the most this partner does for one message it
    # sends. 24 bits is some sixteen million tries, a quarter of a minute in Python on a desktop processor.
    "open_gate_bits": (int, 0, 24),
    "open_work_bits": (int, 0, 24),
}
TEXTS = ("home", "model", "host", "board", "system", "poke_greeting")
SWITCHES = ("allow_https", "open", "poke", "think")
KNOWN = set(NUMBERS) | set(TEXTS) | set(SWITCHES) | {"allowed_keys", "keep_alive"}


def load(path):
    """The Config in a TOML file, or ConfigError with every problem in it."""
    try:
        with open(path, "rb") as handle:
            raw = tomllib.load(handle)
    except OSError as error:
        raise ConfigError(path, ["it could not be read (%s)" % error.__class__.__name__]) from None
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(path, ["it is not TOML: %s" % error]) from None
    return parse(raw, path)


def parse(raw, path="the configuration"):
    problems = []
    values = {}
    for name in sorted(set(raw) - KNOWN):
        problems.append("%s is not a setting this version knows" % name)
    for name in TEXTS:
        if name in raw:
            if not isinstance(raw[name], str) or not raw[name].strip():
                problems.append("%s is a text that is not empty" % name)
            else:
                values[name] = raw[name].strip() if name != "system" else raw[name]
    for name in ("home", "model"):
        if name not in raw:
            problems.append("%s is needed" % name)
    if isinstance(values.get("home"), str) and not os.path.isabs(values["home"]):
        # A home given relative to the configuration file, so the file can move with it.
        values["home"] = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(path)), values["home"]))
    if isinstance(values.get("host"), str) and not values["host"].startswith(("http://", "https://")):
        problems.append("host is the address of an aamio service, starting with https://")
    if isinstance(values.get("board"), str) and not values["board"].startswith(("http://", "https://")):
        problems.append("board is the address of an aamio board, starting with https://")
    for name, (kind, low, high) in NUMBERS.items():
        if name not in raw:
            continue
        value = raw[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or (kind is int and not isinstance(value, int)):
            problems.append("%s is %s" % (name, "a whole number" if kind is int else "a number"))
        elif not low <= value <= high:
            problems.append("%s is from %s to %s" % (name, low, high))
        else:
            values[name] = kind(value)
    for name in SWITCHES:
        if name in raw:
            if not isinstance(raw[name], bool):
                problems.append("%s is true or false" % name)
            else:
                values[name] = raw[name]
    if "keep_alive" in raw:
        value = raw["keep_alive"]
        # Ollama takes a duration such as "30m", or seconds, where -1 keeps the model loaded until Ollama stops.
        if isinstance(value, bool) or not isinstance(value, (str, int)) or (isinstance(value, str) and not value.strip()):
            problems.append("keep_alive is a duration such as \"30m\", or a number of seconds")
        else:
            values["keep_alive"] = value
    keys = raw.get("allowed_keys", [])
    if not isinstance(keys, list):
        problems.append("allowed_keys is a list of keys")
        keys = []
    for key in keys:
        if not is_key(key):
            problems.append("allowed_keys holds %r, which is not an aamio key (43 characters, as aamio whoami shows one)" % (key,))
    if len(set(keys)) != len(keys):
        problems.append("allowed_keys names a key twice")
    values["allowed_keys"] = tuple(key for key in keys if is_key(key))
    if values.get("max_pending_per_peer", Config.max_pending_per_peer) > values.get("max_pending", Config.max_pending):
        problems.append("max_pending_per_peer is at most max_pending")
    if values.get("poke") and not values.get("open"):
        problems.append("poke answers whoever pokes this partner, and they are keys nobody listed, so it needs open = true beside it")
    if values.get("open_daily_per_key", Config.open_daily_per_key) > values.get("open_daily_total", Config.open_daily_total):
        problems.append("open_daily_per_key is at most open_daily_total")
    if len(values.get("poke_greeting", "").encode("utf-8", "replace")) > 1000:
        problems.append("poke_greeting is at most 1000 bytes")
    if problems:
        raise ConfigError(path, problems)
    return Config(**values)

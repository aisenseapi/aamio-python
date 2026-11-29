"""The operator's configuration, from a TOML file.

Every key is checked for its type and range, and a key this version does not know is refused rather than ignored, so a
misspelt limit never quietly falls back to its default. Every problem is said at once.
"""

import os
import tomllib
from dataclasses import dataclass

from aamio.crypto import is_key

DEFAULT_SYSTEM = "Answer briefly and correctly, in the language of the question, from what the question says."


@dataclass(frozen=True)
class Config:
    home: str
    model: str
    allowed_keys: tuple
    allow_https: bool = False
    host: str = None
    system: str = DEFAULT_SYSTEM
    ollama_port: int = 11434
    model_timeout: int = 120
    model_tries: int = 2
    num_predict: int = 160
    temperature: float = 0.2
    keep_alive: str = "30m"
    max_question_bytes: int = 4096
    max_answer_bytes: int = 2000
    max_pending: int = 16
    max_pending_per_peer: int = 2
    send_wait: int = 30
    resend_not_stored: int = 2
    resend_gap: int = 30
    keep_hours: int = 48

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
}
TEXTS = ("home", "model", "host", "system")
KNOWN = set(NUMBERS) | set(TEXTS) | {"allowed_keys", "allow_https", "keep_alive"}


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
    if "allow_https" in raw:
        if not isinstance(raw["allow_https"], bool):
            problems.append("allow_https is true or false")
        else:
            values["allow_https"] = raw["allow_https"]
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
    if problems:
        raise ConfigError(path, problems)
    return Config(**values)

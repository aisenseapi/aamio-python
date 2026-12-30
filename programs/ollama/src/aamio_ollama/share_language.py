"""Language of one local setup request. A running bot reads its own saved settings."""

from contextlib import contextmanager
from contextvars import ContextVar


LANGUAGES = ("nb", "en")
_current = ContextVar("share_language", default="nb")


@contextmanager
def using(lang):
    if lang not in LANGUAGES:
        raise ValueError("Unsupported wizard language")
    token = _current.set(lang)
    try:
        yield
    finally:
        _current.reset(token)


def language():
    return _current.get()


def tr(nb, en):
    return en if language() == "en" else nb

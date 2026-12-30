"""Exact questions and operator-approved answers. No model or document lookup."""

from dataclasses import dataclass
import re
import unicodedata

from . import protocol

MISSING = "Det står ikke i dokumentene jeg har fått."
MISSING_EN = "That isn't in the documents I was given."
NOTICES = {"nb": MISSING, "en": MISSING_EN}


def missing_notice(language: str) -> str:
    """A fixed operator choice. FAQ-only mode never asks a model to detect a language."""
    return NOTICES[language]


@dataclass(frozen=True)
class Entry:
    question: str
    answer: str
    aliases: tuple[str, ...] = ()


def normalized(text):
    """Ignore case, canonical Unicode spelling and runs of whitespace. Keep punctuation and accents."""
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def lookup(config, question: str) -> tuple[str | None, str | None]:
    """Keep the source distinct even when an approved answer uses exactly the words of the notice."""
    if config.faq:
        answer = config.faq_answers.get(normalized(question))
        if answer is not None:
            return answer, "faq"
    return (missing_notice(config.faq_language), "missing") if config.faq_only else (None, None)


def match(config, question: str) -> str | None:
    """A complete approved reply, the FAQ-only notice or None to continue normally."""
    return lookup(config, question)[0]


def parse(rows, only, max_question, max_answer, problems, *, language="nb"):
    """Check the exact bytes a question may take and the JSON room an answer needs."""
    if not isinstance(rows, list):
        problems.append("faq is an array of [[faq]] tables")
        return ()
    if only and not rows:
        problems.append("faq_only requires at least one [[faq]] table")
    if only and protocol.json_size(missing_notice(language)) > max_answer:
        problems.append("max_answer_bytes is too small for the faq_only notice")

    def valid(text, field, *, answer=False):
        if (not isinstance(text, str) or not text.strip()
                or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff]", text)):
            problems.append("%s needs non-empty text without control characters" % field)
        elif answer and protocol.json_size(text) > max_answer:
            problems.append("%s exceeds max_answer_bytes after JSON encoding" % field)
        elif not answer and len(text.encode("utf-8")) > max_question:
            problems.append("%s exceeds max_question_bytes" % field)
        else:
            return True
        return False

    entries = []
    seen = {}
    for i, row in enumerate(rows):
        prefix = "faq[%d]" % i
        if not isinstance(row, dict):
            problems.append("%s is a table" % prefix)
            continue
        before = len(problems)
        for name in sorted(set(row) - {"question", "answer", "aliases"}):
            problems.append("%s.%s is not a setting this version knows" % (prefix, name))
        valid(row.get("answer"), prefix + ".answer", answer=True)
        aliases = row.get("aliases", [])
        if not isinstance(aliases, list):
            problems.append("%s.aliases is a list of questions" % prefix)
            aliases = []
        for j, text in enumerate([row.get("question"), *aliases]):
            field = prefix + (".aliases[%d]" % (j - 1) if j else ".question")
            if valid(text, field):
                key = normalized(text)
                if key in seen:
                    problems.append("%s duplicates %s after normalization" % (field, seen[key]))
                seen[key] = field
        if len(problems) == before:
            entries.append(Entry(row["question"], row["answer"], tuple(aliases)))
    return tuple(entries)

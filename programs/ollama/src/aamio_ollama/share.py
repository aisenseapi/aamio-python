"""Build and try a share locally. Only the operator chooses paths, hosts and ports."""

import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time
import tomllib

from aamio.crypto import b64url, is_key, unb64url

from . import config, faq, knowledge, model, protocol
from .worker import Worker


MAX_MODEL_BYTES = 128
MAX_FAQ_BYTES = 16_000
MAX_QUESTION_BYTES = 4096
_TIMEOUT = "Prøven tok for lang tid. Prøv et kortere spørsmål eller en mindre modell."
OWNER = ("origin", "base", "maker", "changes", "parts", "license", "source")
DEFAULT_LIMIT = 240
FIELDS = {"model", "second", "threshold", "document", "approved", "only", "info", "owner",
          "open", "consent", "key", "meter", "daily", "input", "output"}


class ShareInput(ValueError):
    """Safe to show to the person preparing a share."""


def _check_port(port):
    if type(port) is not int or not 1 <= port <= 65535:
        raise ShareInput("Velg en gyldig lokal Ollama-port.")


def _left(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise ShareInput(_TIMEOUT)
    return left


def _text(value, limit, label):
    if not isinstance(value, str) or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]", value):
        raise ShareInput(f"{label} inneholder ugyldig tekst.")
    if len(value) > limit or len(value.encode("utf-8")) > limit:
        raise ShareInput(f"{label} kan være maks {limit} byte.")
    return value.strip()


def _model_name(value):
    # Allow a registry, namespace and tag. Reject URLs and path segments like "..".
    return (isinstance(value, str) and len(value) <= MAX_MODEL_BYTES
            and protocol.MODEL_NAME.fullmatch(value) is not None)


def _observed(entry, info):
    # Only small labels. The same response may contain private prompts, paths and settings.
    def label(value):
        if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.:+-]{0,127}", value):
            return value
        return ""

    details = entry.get("details")
    details = {**details, **info["details"]} if isinstance(details, dict) else info["details"]
    metadata = info.get("model_info")
    parent = details.get("parent_model")
    if (not _model_name(parent) or parent.lower().endswith((".gguf", ".safetensors", ".bin"))
            or ("/" in parent and ":" not in parent.rsplit("/", 1)[-1])):
        parent = ""
    return {
        "model": entry["name"],
        "digest": label(entry.get("digest")),
        "family": label(details.get("family")),
        "architecture": label(metadata.get("general.architecture")) if isinstance(metadata, dict) else "",
        "parameters": label(details.get("parameter_size")),
        "quantization": label(details.get("quantization_level")),
        "parent": parent,
    }


def _models(port, deadline, selected=None):
    # A model offered for sharing must be installed locally and able to generate text.
    status, raw = model._call(port, "GET", "/api/tags", None, min(5, _left(deadline)))
    data = model._json(raw, "models") if status == 200 else None
    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        raise ShareInput("Klarte ikke å lese modellene i lokal Ollama.")
    models, checked = {}, set()
    for entry in data["models"]:
        if not isinstance(entry, dict) or model._elsewhere(entry):
            continue
        name = entry.get("name")
        if selected is not None and name != selected:
            continue
        if not _model_name(name):
            continue
        base = name.lower().rsplit("/", 1)[-1].split(":", 1)[0]
        if base == "embeddinggemma" or name.lower().endswith((":cloud", "-cloud")) or name in checked:
            continue
        checked.add(name)
        status, raw = model._call(port, "POST", "/api/show", {"model": name}, min(5, _left(deadline)))
        if status != 200:
            continue
        info = model._json(raw, "model")
        if not isinstance(info, dict) or model._elsewhere(info):
            continue
        details = info.get("details")
        if not isinstance(details, dict) or details.get("format") not in model.LOCAL_FORMATS:
            continue
        capabilities = info.get("capabilities")
        if capabilities is None or (isinstance(capabilities, list) and "completion" in capabilities):
            models[name] = _observed(entry, info)
    return models


def _installed(port, selected=None):
    _check_port(port)
    try:
        return _models(port, time.monotonic() + 15, selected)
    except ShareInput:
        raise
    except Exception:
        raise ShareInput("Klarte ikke å hente modellene. Sjekk at Ollama kjører lokalt.") from None


def installed(*, port=11434) -> list[str]:
    """Vis lokale svarmodeller. Porten kommer fra den lokale oppstarten."""
    return list(_installed(port))


def facts(model_name: str, *, port=11434) -> dict:
    """Vis bare det Ollama oppgir om den valgte lokale svarmodellen."""
    model_name = _text(model_name, MAX_MODEL_BYTES, "Modellnavnet")
    if not _model_name(model_name):
        raise ShareInput("Velg en lokal svarmodell.")
    models = _installed(port, model_name)
    if model_name not in models:
        raise ShareInput("Velg en installert lokal svarmodell fra listen.")
    return models[model_name]



def _flag(draft, name):
    flag = draft.get(name, False)
    if type(flag) is not bool:
        raise ShareInput("Velg ja eller nei.")
    return flag


def _int(draft, name, default, maximum):
    n = draft.get(name, default)
    if type(n) is not int or not 1 <= n <= maximum:
        raise ShareInput(f"{name} må være et heltall mellom 1 og {maximum}.")
    return n


def _name(value):
    if not _model_name(value) or value.lower().endswith((":cloud", "-cloud")):
        raise ShareInput("Velg det fulle navnet på en installert, lokal svarmodell.")
    return value


def _public_key(key):
    if not is_key(key) or b64url(unb64url(key)) != key:
        raise ShareInput("Bruk hele den offentlige key-verdien på 43 tegn fra mottakeren.")
    return key


def _quoted(value):
    # JSON strings are TOML basic strings here. All variable names and paths are fixed.
    return json.dumps(value, ensure_ascii=False)


def _rows(rows):
    if not isinstance(rows, list) or len(rows) > 100:
        raise ShareInput("Veiviseren tar inntil 100 godkjente svar.")
    for row in rows:
        if (not isinstance(row, dict) or set(row) - {"question", "answer", "aliases"}
                or not isinstance(row.get("aliases", []), list)):
            raise ShareInput("Hvert godkjent svar trenger et spørsmål og et svar.")
        yield {
            "question": _text(row.get("question"), MAX_QUESTION_BYTES, "Spørsmålet"),
            "answer": _text(row.get("answer"), 2000, "Svaret"),
            "aliases": [_text(item, MAX_QUESTION_BYTES, "Alternativt spørsmål") for item in row.get("aliases", [])],
        }


def _declaration(draft, primary, second, observed, document):
    owner = draft.get("owner", {})
    if not isinstance(owner, dict) or set(owner) - set(OWNER):
        raise ShareInput("Sjekk feltene i modellinformasjonen.")
    info = {"model": primary, **observed}
    if second:
        info["second"] = second
    for key in OWNER:
        value = _text(owner.get(key, ""), 400, "Opplysningen")
        if len(value) > 160 or any(not c.isprintable() for c in value):
            raise ShareInput("Bruk én linje med inntil 160 synlige tegn per felt i modellinfo.")
        if value:
            info[key] = value
    info["lookup"] = "FAQ · embeddinggemma" if document else "Av"
    return info


def build(draft, *, preview=False, port=11434, folder=None, verify=True):
    """Render only whitelisted fields. Parse with the actual worker before any activation."""
    if not isinstance(draft, dict) or set(draft) - FIELDS:
        raise ShareInput("Ukjent innstilling. Last siden på nytt.")
    _check_port(port)
    only = _flag(draft, "only")
    primary = "faq-only" if only else _name(draft.get("model"))
    second = draft.get("second", "")
    document = _text(draft.get("document", ""), MAX_FAQ_BYTES, "Dokumentasjonen")
    approved = list(_rows(draft.get("approved", [])))
    if only and (document or second or draft.get("meter")):
        raise ShareInput("Velg bare godkjente svar uten modellvalg, dokumentsøk eller tokenkvote.")
    if second != "":
        _name(second)
        if second == primary:
            raise ShareInput("Velg to ulike modeller for automatisk valg.")
    public = not preview and _flag(draft, "open")
    if public and not _flag(draft, "consent"):
        raise ShareInput("Bekreft at du vil åpne for spørsmål fra ukjente.")
    metered = not preview and _flag(draft, "meter")
    if public and (metered or draft.get("key")):
        raise ShareInput("Åpen deling kan ikke ha en privat nøkkelregel eller saldo.")
    keys = [] if public or preview else [_public_key(draft.get("key"))]
    details = not preview and _flag(draft, "info")
    observed = {}
    if verify and not only:
        observed = facts(primary, port=port)
        if second:
            facts(second, port=port)
    declaration = _declaration(draft, primary, second, observed, document) if details else {}
    lines = ['home = "vert"', "model = " + _quoted(primary), "allowed_keys = " + _quoted(keys)]
    if port != 11434:
        lines.append(f"ollama_port = {port}")
    if details:
        lines.append("model_info = true")
    if public:
        hello = "no comment"
        if declaration:
            hello = "aamio-model/1 " + json.dumps(declaration, ensure_ascii=False, separators=(",", ":"))
            if len(hello.encode("utf-8")) > 1000:
                raise ShareInput("Modellinfo overstiger 1000 byte. Kort ned teksten eller slå av deling av modellinfo.")
        lines += ["open = true", "poke = true", "open_daily_per_key = 30", "open_daily_total = 200",
                  "poke_greeting = " + _quoted(hello)]
    elif keys:
        lines.append("allow_https = true")
    if only:
        lines.append("faq_only = true")
    if document and not second:
        lines.append('default_knowledge = "docs"')
    if second:
        limit = _int(draft, "threshold", DEFAULT_LIMIT, 4096)
        lines += ["", "[router]", "enabled = true", 'fallback = "short"', f"long_question_chars = {limit}"]
        for name, tag in (("short", primary), ("long", second)):
            lines += ["", f"[profiles.{name}]", "model = " + _quoted(tag), f'description = "{name} questions"']
            if document:
                lines.append('knowledge = "docs"')
    if document:
        lines += ["", "[knowledge.docs]", 'database = "knowledge.sqlite"', 'sources = ["faq.md"]',
                  'embedding_model = "embeddinggemma"', 'question_prefix = "task: search result | query: "',
                  'document_prefix = "title: none | text: "', 'min_score = 0.25', "missing = " + _quoted(faq.MISSING)]
        if port != 11434:
            lines.append(f"ollama_port = {port}")
    if metered:
        lines += ["", "[metering]", "enabled = true", "receipts = true", "", "[[customers]]",
                  'name = "kunde"', 'key = ' + _quoted(keys[0]),
                  "models = " + _quoted([primary, second] if second else [primary]),
                  "daily_questions = %d" % _int(draft, "daily", 30, 10000),
                  "input_tokens = %d" % _int(draft, "input", 100000, 100000000),
                  "output_tokens = %d" % _int(draft, "output", 30000, 100000000)]
    for row in approved:
        lines += ["", "[[faq]]"]
        lines += [k + " = " + _quoted(v) for k, v in row.items()]
    content = "\n".join(lines) + "\n"
    try:
        cfg = config.parse(tomllib.loads(content), str(Path(folder or ".") / "partner.toml"))
    except config.ConfigError as exc:
        raise ShareInput("Sjekk oppsettet. " + " ".join(exc.problems)) from None
    except (ValueError, RecursionError):
        raise ShareInput("Kunne ikke lese oppsettet.") from None
    return cfg, content, document, declaration


def preview(draft, question, *, port=11434):
    question = _text(question, MAX_QUESTION_BYTES, "Spørsmålet")
    if not question:
        raise ShareInput("Skriv et spørsmål.")
    try:
        with TemporaryDirectory(prefix="aamio-preview-") as folder:
            cfg, _, doc, _ = build(draft, preview=True, port=port, folder=folder, verify=False)
            fixed, source = faq.lookup(cfg, question)
            if fixed is not None:
                return {"answer": fixed, "source": source}
            facts(cfg.model, port=port)
            if cfg.router:
                facts(cfg.profiles[1].model, port=port)
            if doc:
                Path(folder, "faq.md").write_text(doc, encoding="utf-8", newline="\n")
                knowledge.sync(cfg.active_knowledge[0])
            # No worker.open(), key, home or queue. Use the real routing and generation logic.
            with model.answer_info() as info:
                answer = Worker(cfg)._ask_model(question)
            return {"answer": protocol.fit(answer, cfg.max_answer_bytes)[0], **info}
    except ShareInput:
        raise
    except knowledge.KnowledgeError:
        raise ShareInput("Kunne ikke lage søkeindeks. Kontroller teksten og lokal embeddinggemma.") from None
    except model.ModelError as exc:
        if exc.code == "timeout":
            raise ShareInput(_TIMEOUT) from None
        raise ShareInput("Modellkallet mislyktes. Sjekk lokal Ollama og eventuelt embeddinggemma.") from None
    except (ValueError, OSError):
        raise ShareInput("Kunne ikke gjennomføre den lokale prøven. Sjekk Ollama og lokal lagringsplass.") from None

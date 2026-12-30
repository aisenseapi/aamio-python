"""aamio-ollama on the command line.

    aamio-ollama init --config partner.toml [--home HOME --model MODEL] [--source FILE_OR_URL]
    aamio-ollama share [--terminal | --no-browser] [--lang nb|en] [--directory PATH]
    aamio-ollama share --config FILE
    aamio-ollama knowledge sync|status --config partner.toml [--name NAME]
    aamio-ollama doctor --config partner.toml [--probe] [--keep-alive TIME]
    aamio-ollama run --config partner.toml [--keep-alive TIME]
    aamio-ollama usage|balance --config partner.toml [--partner NAME] [--json]
    aamio-ollama credit NAME --config partner.toml --id ID [--input N] [--output N] [--json]
    aamio-ollama ask --home ASKING_HOME PARTNER "question" [--id ID] [--wait 120] [--json]
    aamio-ollama ask --poke KEY_OR_LINK "question" [--board BOARD] [--wait 120] [--json]
"""

import argparse
from dataclasses import replace
import json
import os
import re
import shlex
import signal
import sqlite3
import sys
import threading
import time

from aamio import storage
from aamio.client import DEFAULT_BOARD, DEFAULT_HOST
from aamio.crypto import b64url, hash_prefix, is_key, unb64url
from aamio.errors import code_of
from aamio.runtime import Runtime

from . import __version__, client, model, protocol
from .config import MAX_TOKENS, ConfigError, load, parse
from .door import board_for
from .jobs import Jobs, JobsError
from .instances import serve
from .routing import decide
from .worker import Worker

PROBE = "Reply with one word: ready?"
# Write these to new configurations only. Changing the parser defaults would invalidate old indexes.
EMBEDDINGGEMMA = {
    "question_prefix": "task: search result | query: ",
    "document_prefix": "title: none | text: ",
    "min_score": 0.25,
}


def _argument(value):
    """Quote a path for the setup instructions (PowerShell on Windows)."""
    if os.name == "nt":
        return "'" + str(value).replace("'", "''") + "'"
    return shlex.quote(str(value))


def _stamp(line):
    print("%s %s" % (time.strftime("%H:%M:%S"), line), file=sys.stderr, flush=True)


def _keep_alive(text):
    """Use a JSON number for seconds (including zero) and a string for a duration."""
    if text == "-1" or re.fullmatch(r"[0-9]+", text):
        return int(text)
    if re.fullmatch(r"(?:[0-9]+(?:\.[0-9]+)?(?:h|m|s|ms|us|ns))+", text):
        return text
    raise argparse.ArgumentTypeError("use -1 to keep loaded, 0 to unload, seconds or a duration such as 30m")


def _config(path, keep_alive=None):
    try:
        config = load(path)
        if config.router and config.router.enabled:
            # doctor and startup check the actual fallback, including its think setting.
            fallback = next(p for p in config.profiles if p.name == config.router.fallback)
            config = replace(config, model=fallback.model, ollama_port=fallback.ollama_ports[0],
                             think=fallback.think, num_predict=fallback.num_predict, model_tries=1)
        if keep_alive is not None:
            config = replace(config, keep_alive=keep_alive)
        return config, None
    except ConfigError as error:
        return None, error


def init(args):
    """Write only the requested TOML. Never open a home, start a listener or fetch a source here."""
    if os.path.lexists(args.config):
        print("That configuration already exists. Choose another path.", file=sys.stderr)
        return 2
    try:
        interactive = args.home is None or args.model is None
        home = args.home
        if home is None:
            home = input("Aamio home, relative to the config [home]: ").strip() or "home"
        model_name = args.model if args.model is not None else input("Installed local Ollama model: ").strip()
        sources = args.source
        if interactive and not sources:
            first = input("Optional public document path or HTTPS URL [none]: ").strip()
            if first:
                sources = [first]
    except (EOFError, KeyboardInterrupt):
        print("Setup cancelled.", file=sys.stderr)
        return 2

    if (not home.strip() or not model_name.strip() or model_name.lower().strip().endswith((":cloud", "-cloud"))
            or re.search(r"[\x00-\x1f\x7f]", home + model_name)):
        print("Supply a home and a local Ollama model.", file=sys.stderr)
        return 2
    raw = {"home": home, "model": model_name}
    if sources:
        raw["default_knowledge"] = "docs"
        raw["knowledge"] = {"docs": {"database": "knowledge.sqlite", "sources": sources,
                                    "embedding_model": "embeddinggemma", **EMBEDDINGGEMMA}}
    try:
        config = parse(raw, args.config)
    except ConfigError as error:
        for problem in error.problems:
            print("configuration: " + problem, file=sys.stderr)
        return 2
    # JSON string escaping also quotes backslashes in Windows paths for TOML basic strings.
    lines = ["home = " + json.dumps(home, ensure_ascii=False), "model = " + json.dumps(model_name, ensure_ascii=False),
             "# Add trusted public keys before running. Public access is off.", "allowed_keys = []"]
    if sources:
        lines.extend(['default_knowledge = "docs"', "", "[knowledge.docs]"])
        for key, value in raw["knowledge"]["docs"].items():
            if key == "embedding_model":
                lines.append("# These prefixes and the threshold are for EmbeddingGemma. Review them if you change models.")
            lines.append(key + " = " + json.dumps(value, ensure_ascii=False))
    try:
        data = ("\n".join(lines) + "\n").encode("utf-8")
        with os.fdopen(os.open(args.config, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as file:
            file.write(data)
    except FileExistsError:
        print("That configuration already exists. Choose another path.", file=sys.stderr)
        return 2
    except (OSError, UnicodeError, ValueError):
        print("Could not write the configuration. Check the directory and its permissions.", file=sys.stderr)
        return 1
    path = _argument(args.config)
    print("Configuration created. Access is off. No identity was created or shared.")
    print("For a new home, initialise it with the aamio service: aamio --home %s init" % _argument(config.home))
    print("For private access, add a partner, check its route and put its public key in allowed_keys.")
    if sources:
        print("With embeddinggemma installed, index your sources: aamio-ollama knowledge sync --config %s" % path)
    print("Check the setup before starting: aamio-ollama doctor --config %s --probe" % path)
    return 0


def _index_status(item, sync=False, *, probe_timeout=None):
    from . import knowledge

    try:
        result = knowledge.sync(item) if sync else knowledge.status(item)
        if probe_timeout is not None and result.get("ready") is True:
            knowledge.probe(item, timeout=probe_timeout)
        return result
    except knowledge.KnowledgeError as error:
        # KnowledgeError is the index's redacted operator diagnostic.
        return {"ready": False, "error": str(error)}
    except (model.ModelError, OSError):
        return {"ready": False, "error": "check local Ollama and the index directory"}
    except Exception:
        # An unexpected provider or database exception can quote source content.
        return {"ready": False, "error": "unexpected knowledge error"}


def knowledge_command(args):
    """Explicit maintenance, including indexes prepared before a profile is enabled."""
    config, error = _config(args.config)
    if error is not None:
        for problem in error.problems:
            print("configuration: " + problem, file=sys.stderr)
        return 2
    selected = [item for item in config.knowledge if args.name is None or item.name == args.name]
    if not selected:
        print("No matching knowledge table. Check --name and the configuration.", file=sys.stderr)
        return 2
    results = {item.name: _index_status(item, sync=args.operation == "sync") for item in selected}
    print(json.dumps(results, sort_keys=True))
    return 0 if all(result.get("ready") is True for result in results.values()) else 1


def _credit_amount(text):
    if not re.fullmatch(r"[0-9]{1,16}", text) or int(text) > MAX_TOKENS:
        raise argparse.ArgumentTypeError("a token amount is a whole number from 0 to %d" % MAX_TOKENS)
    return int(text)


def meter_command(args):
    """Local administration. No service, model or runtime identity is needed to inspect the ledger."""
    from .ledger import admin

    config, error = _config(args.config)
    if error is not None:
        for problem in error.problems:
            print("configuration: " + problem, file=sys.stderr)
        return 2
    if not config.metering:
        print("Metering is off. Enable it for fixed partners in the configuration first.", file=sys.stderr)
        return 2
    options = {}
    if args.command == "credit":
        if not args.input_tokens and not args.output_tokens:
            print("Supply a positive amount with --input or --output.", file=sys.stderr)
            return 2
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", args.id):
            print("Use a stable --id of 1 to 128 characters starting with a letter or digit (A-Z a-z 0-9 . _ : -).", file=sys.stderr)
            return 2
        options.update(input_tokens=args.input_tokens, output_tokens=args.output_tokens, credit_id=args.id)
    try:
        report = admin(config, args.command, partner=args.partner, **options)
    except ValueError as failure:
        print(str(failure), file=sys.stderr)
        return 2
    except JobsError as failure:
        print("Ledger: %s" % failure, file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error):
        print("Cannot access the local ledger. Check the home and database. Retry any credit with the same --id.", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, sort_keys=True))
        return 0
    if args.command == "credit":
        print("Credit applied." if report["applied"] else "Credit already recorded. Nothing added.")
    for item in report["customers"]:
        daily = ""
        if item["daily_questions"] is not None:
            daily = " (%d of %d questions on %s UTC)" % (item["today"], item["daily_questions"], report["day"])
        if args.command == "usage":
            print("%s: %d answers, %d input tokens and %d output tokens used%s"
                  % (item["name"], item["answers"], item["input_used"], item["output_used"], daily))
        else:
            incoming = item["input_remaining"]
            outgoing = item["output_remaining"]
            print("%s: %s input tokens and %s output tokens remaining%s"
                  % (item["name"], "unlimited" if incoming is None else incoming, "unlimited" if outgoing is None else outgoing, daily))
        if item["blocked"]:
            reason = {
                "daily_limit": "daily question limit reached. Try again on the next UTC day",
                "input_exhausted": "no input tokens left. Add input credit",
                "output_exhausted": "no output tokens left. Add output credit",
                "unaffordable": "%d consecutive answers exceeded the balance. Add credit before retrying"
                                % item["consecutive_unaffordable"],
            }
            print("  blocked: " + reason[item["blocked_reason"]])
    return 0


def _archive_info(home, info):
    """Read the same policy as the core, including when the running worker owns the home."""
    policy = storage.read_policy(home)
    if policy["mode"] == "off":
        info("The partner archive is off. Earlier copies may still exist. The worker queue is separate.")
        return
    limits = []
    if policy["mode"] == "days":
        limits.append("%d days" % policy["days"])
    if policy.get("max_mb"):
        limits.append("%s MB at cleanup" % policy["max_mb"])
    info("The aamio archive keeps partner questions and answers in plaintext (%s). The worker queue is separate."
         % (", ".join(limits) or "no time or size limit"))
    if not limits:
        command = "aamio --home " + _argument(home)
        info("To change this home after stopping the worker, choose one:")
        info(command + " archive off")
        info(command + " archive days:7")


def doctor(path, probe, *, keep_alive=None):
    """Every check, one line each: ok, or !! with what to do. 0 when nothing needs doing, else 1."""
    problems = []

    def ok(line):
        print("ok    " + line)

    def bad(line):
        problems.append(line)
        print("!!    " + line)

    def info(line):
        print("      " + line)

    config, error = _config(path, keep_alive)
    if config is None:
        for problem in error.problems:
            bad("configuration: " + problem)
        return 1
    ok("configuration %s" % path)
    if config.metering:
        from .ledger import admin

        try:
            admin(config, "balance")
        except (JobsError, ValueError) as failure:
            bad("metering: %s" % failure)
            return 1
        except (OSError, sqlite3.Error):
            bad("cannot read the local ledger. Check the home and database")
            return 1
        ok("metering for %d fixed partner(s), %d customer rule(s), receipts %s"
           % (len(config.allowed_keys), len(config.customers), "on" if config.receipts else "off"))
        unbounded = len(config.allowed_keys) - len(config.customers)
        if unbounded:
            info("%d allowed key(s) have no customer rule and no token, model or daily limit" % unbounded)
        info("check usage and balance locally. Initial credits apply once per key. Use credit --id for top-ups")
        if config.open:
            info("the public door stays open with separate daily limits. It never draws on a customer's balance")
    for item in config.active_knowledge:
        if item.embedding_model in ("embeddinggemma", "embeddinggemma:latest") and (
                not item.question_prefix or not item.document_prefix):
            info("Optional for [knowledge.%s]: try these EmbeddingGemma settings. Edit existing entries in place."
                 % item.name)
            for key, value in EMBEDDINGGEMMA.items():
                if key == "min_score" or not getattr(item, key):
                    info("%s = %s" % (key, json.dumps(value)))
            info("Keep custom settings you need. After changing prefixes run aamio-ollama knowledge sync --config %s"
                 % _argument(path))
        state = _index_status(item, probe_timeout=min(config.model_timeout, 60) if probe else None)
        if state.get("ready") is True:
            ok("knowledge %s has a local index" % item.name
               + (" and the embedding probe passed on port %d" % item.ollama_port if probe else ""))
        elif probe:
            bad("knowledge %s: check the index and embedding model on port %d (%s). "
                "Run aamio-ollama knowledge sync with this --config if the index needs updating"
                % (item.name, item.ollama_port, state.get("error", "index not ready")))
        else:
            bad("knowledge %s is unavailable. Run aamio-ollama knowledge sync with this --config" % item.name)
    if not config.faq_only:
        info("keep_alive = %s (requested model retention after a call)" % config.keep_alive)
    service = (config.host or os.environ.get("AAMIO_HOST") or DEFAULT_HOST).rstrip("/")
    backend = "FAQ only, no Ollama calls" if config.faq_only else "model %s at 127.0.0.1:%d" % (config.model, config.ollama_port)
    info("%s, home %s, HTTPS for listed partners %s" % (backend, config.home, "on" if config.allow_https else "off"))
    if config.allowed_keys:
        names = ("AAMIO_LAN_BIND", "AAMIO_LAN_PORT", "AAMIO_LAN_PEERS", "AAMIO_LAN_BROADCAST")
        info("LAN environment overrides: " + (", ".join(name for name in names if name in os.environ) or "none"))
        info("two LAN homes on one machine need different UDP ports, reciprocal peers and a transport binding in each home")

    home = config.home
    busy = False
    if not os.path.isfile(os.path.join(home, "key")):
        bad('%s is not an aamio home with an identity: make it with aamio --home %s init, and add the partners there' % (home, _argument(home)))
    else:
        if config.allowed_keys:
            _archive_info(home, info)
        try:
            rt = Runtime(home=home, host=config.host)
        except Exception as failure:
            rt = None
            if code_of(failure) == "home_in_use":
                busy = True
                info("the home is in use, as by aamio-ollama run: its partners and routes are checked when it is stopped")
            else:
                bad("the home could not be opened: %s" % failure)
        if rt is not None:
            try:
                ok("home %s, identity %s" % (home, rt.keys.public))
                if config.open and config.poke and service == DEFAULT_HOST and board_for(config, service)[0] == DEFAULT_BOARD:
                    info("public contact link for this identity: " + client.poke_url(rt.keys.public))
                _check_partners(rt, config, ok, bad)
            finally:
                rt.close()

    if config.open:
        ok("open: a key nobody listed may ask through the door, %d question(s) a day for one key and %d a day in all"
           % (config.open_daily_per_key, config.open_daily_total))
        info("the door asks %s of who writes there, and at most %s is done for a message that goes out: an answer to an address that requires more is not sent"
             % (_bits(config.open_gate_bits), _bits(config.open_work_bits)))
        if config.poke:
            board, problem = board_for(config, config.host or os.environ.get("AAMIO_HOST") or DEFAULT_HOST)
            if problem is not None:
                bad(problem)
            else:
                info("pokes for this key are looked for on %s, and answered with the door's address" % board)
        else:
            info("poke is off: a key has to be given the door's address another way")
        if config.faq_only:
            info("anyone with the key can request the approved answers")
        elif config.active_knowledge:
            info("answers are signed by this home's key and can include indexed text. Use only public documentation")
        else:
            info("what the model says goes out signed by this home's key, to whoever asked: it reads no files and calls no tools, and it can be wrong")

    if config.faq:
        info("%d approved FAQ answer(s), %s" % (len(config.faq), "FAQ only" if config.faq_only else "checked before inference"))
    if config.model_info:
        info("model information is enabled on replies, including the name of the selected model")
    try:
        names = None if config.faq_only else model.installed(config.ollama_port)
    except model.ModelError as failure:
        names = None
        bad("Ollama does not answer on 127.0.0.1:%d (%s): start it, or set ollama_port" % (config.ollama_port, failure.code))
    if names is not None:
        ok("Ollama answers on 127.0.0.1:%d with %d model(s)" % (config.ollama_port, len(names)))
        local = False
        if config.model in names:
            ok("the model %s is installed" % config.model)
            local = _check_local(config, ok, bad)
        else:
            bad("the model %s is not installed here%s: set model to the exact name Ollama lists, or fetch it with ollama pull %s"
                % (config.model, " (installed: %s)" % ", ".join(names) if names else "", config.model))
        if probe and local:
            began = time.monotonic()
            system, temperature = config.system, config.temperature
            if config.router and config.router.enabled:
                fallback = next(p for p in config.profiles if p.name == config.router.fallback)
                system, temperature = fallback.generation(config)
            try:
                text = model.chat(config.ollama_port, config.model, system, PROBE, config.model_timeout,
                                  config.num_predict, temperature, config.keep_alive, think=config.think)
                ok("the model answered a test question in %.1f s, %d bytes" % (time.monotonic() - began, len(text.encode("utf-8"))))
            except model.ModelError as failure:
                bad("the model did not answer a test question: %s%s" % (failure, ". Ollama's own log says why: a model that cannot load is one cause"
                                                                       if failure.code.startswith("http_5") else ""))

    if not config.faq_only and config.router and config.router.enabled:
        router = config.router
        info("routing enabled, fallback %s, one model attempt per job" % router.fallback)
        try:
            if router.long_question_chars:
                ok("local selection at %d characters, no selector model needed" % router.long_question_chars)
            elif probe:
                selected = decide(router, config.profiles, PROBE, time.monotonic() + router.timeout_ms / 1000,
                                  config.keep_alive)
                ok("the router selected profile %s" % selected)
            else:
                model.where(router.ollama_port, router.model, timeout=3)
                ok("the decision model is local at port %d" % router.ollama_port)
        except model.ModelError as exc:
            bad("router check failed (%s), check /v1/systemone and the timeout" % exc.code)
        for profile in config.profiles:
            for port in profile.ollama_ports:
                try:
                    model.where(port, profile.model, timeout=3, think=profile.think)
                    if probe and router.long_question_chars and profile.name != router.fallback:
                        system, temperature = profile.generation(config)
                        model.chat(port, profile.model, system, PROBE, config.model_timeout, profile.num_predict,
                                   temperature, config.keep_alive, think=profile.think)
                    ok("profile %s on port %d has local weights" % (profile.name, port))
                except model.ModelError as exc:
                    bad("profile %s on port %d failed (%s)" % (profile.name, port, exc.code))

    if os.path.isfile(config.jobs_path):
        jobs = None
        try:
            jobs = Jobs(config.jobs_path)
            summary = jobs.summary()
            states = summary["states"]
            ok("queue: %d waiting for the model, %d to send, %d carried by a transport; %d delivered, %d uncertain, %d failed"
               % (states["received"] + states["generating"], states["ready"] + states["sending"], states["submitted"],
                  states["delivered"], states["uncertain"], states["failed"]))
            if summary["oldest_waiting_seconds"] is not None:
                info("the oldest question has waited %d s" % summary["oldest_waiting_seconds"])
            if summary["conflicts"]:
                info("%d question(s) came under an id already used for another question, and were not answered" % summary["conflicts"])
            if summary["refused"]:
                info("not answered since the queue was made: " + ", ".join("%s %d" % item for item in summary["refused"].items()))
            today = summary["open"]
            if config.open or today["asked"] or today["doors"]:
                info("through the door today, %s in UTC: %d question(s) from %d key(s), %d told a quota was used up, %d greeting(s) tried; %d door(s) stand"
                     % (today["day"], today["asked"], today["keys"], today["noticed"], today["greeted"], today["doors"]))
            for job in jobs.uncertain()[:10]:
                info("%s %s for key %s...: %s" % (job["state"], job["request_id"][:8], job["peer"][:8], job["note"] or job["transport_outcome"] or ""))
        except JobsError as failure:
            bad("queue: %s" % failure)
        except (OSError, sqlite3.Error):
            bad("cannot read the local queue. Check the home and database")
        finally:
            if jobs is not None:
                jobs.close()
    else:
        info("no queue yet: it is made at the first run")

    if problems:
        info("Fix the %d check(s) marked !! and run doctor again." % len(problems))
    elif not busy:
        if probe:
            info("Checks passed. Start answering with: aamio-ollama run --config %s" % _argument(path))
        else:
            info("Test the models before starting: aamio-ollama doctor --config %s --probe" % _argument(path))
    return 1 if problems else 0


def _bits(bits):
    return "%d bits of proof of work" % bits if bits else "no proof of work"


def _check_local(config, ok, bad):
    """Whether Ollama says the model's weights are on this machine, said as a line either way."""
    try:
        model.where(config.ollama_port, config.model, think=config.think)
    except model.ModelError as failure:
        if failure.code == "cloud":
            bad("%s: no question goes to it. Set model to one whose weights are here. OLLAMA_NO_CLOUD=1 on the Ollama "
                "server refuses cloud models there as well" % failure)
        elif failure.code == "not_local":
            bad("%s: no question goes to it. Set model to one ollama pull has fetched" % failure)
        elif failure.code == "unsupported_think":
            bad(str(failure))
        else:
            bad("Ollama could not say where the model %s runs (%s): %s" % (config.model, failure.code, failure))
        return False
    ok("the model %s has its weights on this machine" % config.model)
    if config.think is not None:
        ok("the model supports think=%s" % str(config.think).lower())
    if config.model_parallel > 1:
        ok("up to %d model requests at once. Check the Ollama server's parallel capacity separately" % config.model_parallel)
    return True


def _check_partners(rt, config, ok, bad):
    if not config.allowed_keys:
        if config.open:
            ok("no key is listed: every question comes through the door")
        else:
            bad("allowed_keys is empty, so nobody may ask: add the keys of the partners that may, or set open = true for keys nobody listed")
        return
    worker = Worker(config)
    worker.rt = rt
    for key in config.allowed_keys:
        if key == rt.keys.public:
            bad("allowed_keys names this home's own key")
            continue
        partner = rt.partner_by_key(key)
        if partner is None:
            bad('key %s may ask, but is no partner in the home: aamio --home "%s" partner add NAME %s' % (key, config.home, key))
            continue
        problem, limit = worker.route(key)
        if problem == "no_route":
            bad('%s has no transport, and allow_https is false: aamio --home "%s" transport bind %s lan' % (partner["name"], config.home, partner["name"]))
        elif problem is not None:
            bad("%s may ask, but no answer can go to it: %s" % (partner["name"], problem))
        else:
            ok("%s may ask%s" % (partner["name"], ", over a sealed transport that takes %d bytes" % limit if limit else ", over the aamio service"))


def run(path, *, keep_alive=None):
    config, error = _config(path, keep_alive)
    if config is None:
        for problem in error.problems:
            print("configuration: " + problem, file=sys.stderr)
        return 2
    try:
        if not config.faq_only:
            model.where(config.ollama_port, config.model, think=config.think)
    except model.ModelError as failure:
        if failure.code == "unsupported_think":
            _stamp("will not start: %s" % failure)
            return 2
        if failure.code in ("cloud", "not_local"):
            _stamp("will not start: %s. Set model to one whose weights are on this machine" % failure)
            return 2
        # Ollama may start later, or fetch the model: each question is checked before the model gets it.
        _stamp("Ollama could not say yet where %s runs (%s): each question is checked before the model is asked" % (config.model, failure.code))
    stop = threading.Event()

    def on_signal(signum, frame):
        if stop.is_set():
            raise KeyboardInterrupt
        stop.set()
        _stamp("stopping after this turn; Ctrl+C again stops at once")

    # SIGBREAK is Windows' Ctrl+Break, and what a service manager or a script sends a process group there to stop it.
    signal.signal(signal.SIGINT, on_signal)
    for name in ("SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), on_signal)
    worker = Worker(config, log=_stamp)
    try:
        worker.open()
    except Exception as failure:
        _stamp("could not start: %s" % failure)
        return 1
    backend = "approved FAQ only" if config.faq_only else "%s on 127.0.0.1:%d" % (config.model, config.ollama_port)
    _stamp("aamio-ollama %s answers as %s with %s, for %d key(s)%s. Ctrl+C stops."
           % (__version__, worker.rt.keys.public, backend, len(config.allowed_keys),
              " and, through its door, for any key%s" % (", which finds it by poking %s" % worker.door.prefix if config.poke else "") if worker.door is not None else ""))
    try:
        worker.run(stop)
    except KeyboardInterrupt:
        pass
    finally:
        worker.close()
        _stamp("stopped")
    return 0


def ask_open(args):
    """ask --poke: the question goes to an open partner from a key made for it, and no home is used."""
    request_id = protocol.new_id() if args.id is None else args.id
    notes = []
    if args.id:
        # The partner knows a question by the key that asked and the id, and every run here asks as a new key.
        print("with --poke every run asks as a new key, so --id names this question and does not get the answer to an earlier run",
              file=sys.stderr)
    try:
        key = client.poke_key(args.partner, host=args.host)
        _stamp("poking %s to ask as %s" % (hash_prefix(key), request_id))
        reply = client.knock(key, args.question, host=args.host, board=args.board, wait=args.wait, request_id=request_id,
                             log=_stamp if args.verbose else None, notes=notes)
    except client.KnockFailed as failure:
        print(str(failure), file=sys.stderr)
        return 2
    finally:
        for note in notes:
            print(note, file=sys.stderr)
    if reply is None:
        print("no answer within %d s. The partner may not be running, may not answer pokes, or may be busy. The same command asks again, "
              "as a new key, and so as a new question to the partner." % args.wait, file=sys.stderr)
        return 4
    if args.json:
        print(json.dumps(reply, ensure_ascii=False))
    else:
        print(protocol.shown(reply["text"] if reply["kind"] == "answer" else "error %s: %s" % (reply["code"], reply["text"])))
    return 0 if reply["kind"] == "answer" else 3


def _other_messages(count):
    if count:
        print("The asking home also read %d other message(s). Use a dedicated home for questions." % count,
              file=sys.stderr)


def ask(args):
    # Reject a missing retry value before creating a fresh key or request id.
    if args.id is not None and not protocol.ID.fullmatch(args.id):
        print("--id requires 32 lowercase hex characters", file=sys.stderr)
        return 2
    if not args.question.strip():
        print("Supply a non-empty question.", file=sys.stderr)
        return 2
    if args.wait < 0 or args.every <= 0:
        print("--wait must be non-negative and --every must be positive", file=sys.stderr)
        return 2
    if args.poke:
        return ask_open(args)
    try:
        rt = Runtime(home=args.home, host=args.host)
    except Exception as failure:
        print("the asking home could not be opened: %s" % failure, file=sys.stderr)
        return 2
    rt.work_budget = max(1, min(30, args.wait))
    request_id = protocol.new_id() if args.id is None else args.id
    try:
        _stamp("asking %s as %s" % (args.partner, request_id))
        reply = client.ask(rt, args.partner, args.question, request_id=request_id, wait=args.wait, every=args.every,
                           log=_stamp if args.verbose else None, retry=args.id is not None)
    except client.ReadFailed as failure:
        _other_messages(failure.other_messages)
        print("The inbox could not be read. The outcome is unknown. Retry with --id %s and the same home, "
              "partner and question." % request_id, file=sys.stderr)
        return 4
    except ValueError as failure:
        print(str(failure), file=sys.stderr)
        return 2
    finally:
        rt.close()
    if reply is None:
        print("no answer within %d s. The outcome is unknown. Check the link, the partner's allowed keys and both routes. "
              "Ask again with --id %s and the same text to recover a saved answer." % (args.wait, request_id), file=sys.stderr)
        return 4
    _other_messages(reply.get("other_messages", 0))
    if args.json:
        print(json.dumps(reply, ensure_ascii=False))
    else:
        print(protocol.shown(reply["text"] if reply["kind"] == "answer" else "error %s: %s" % (reply["code"], reply["text"])))
    return 0 if reply["kind"] == "answer" else 3


class _Parser(argparse.ArgumentParser):
    def _parse_optional(self, arg_string):
        # A canonical base64url public key can start with '-' or '--'.
        # Treat it as a value for both positional partners and --partner.
        if arg_string.startswith("-") and is_key(arg_string) and b64url(unb64url(arg_string)) == arg_string:
            return None
        return super()._parse_optional(arg_string)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except (AttributeError, ValueError):
            pass
    parser = _Parser(prog="aamio-ollama", description="A local Ollama model as an aamio partner.")
    parser.add_argument("--version", action="version", version="aamio-ollama %s" % __version__)
    commands = parser.add_subparsers(dest="command", required=True)
    sharing = commands.add_parser("share", help="set up and share a model in your browser or terminal", allow_abbrev=False)
    mode = sharing.add_mutually_exclusive_group()
    mode.add_argument("--terminal", action="store_true", help="interactive setup without a browser or web server")
    mode.add_argument("--no-browser", action="store_true", help="print the private local URL without opening it")
    mode.add_argument("--config", metavar="FILE", help="run an existing configuration in the foreground")
    sharing.add_argument("--directory", metavar="PATH", help="parent directory for new shares (default: ~/.aamio-ollama)")
    sharing.add_argument("--lang", choices=("nb", "en"), help="language for a new share (default: nb, Norwegian Bokmål)")
    setup = commands.add_parser("init", help="create a private configuration without creating keys or starting a worker")
    setup.add_argument("--config", default="partner.toml", help="new file to create (default: partner.toml)")
    setup.add_argument("--home", help="path to the aamio home, relative to the config")
    setup.add_argument("--model", help="installed local Ollama model")
    setup.add_argument("--source", action="append", metavar="FILE_OR_URL",
                       help="enable knowledge with a public document path or HTTPS URL, repeat for more")
    indexes = commands.add_parser("knowledge", help="maintain optional local knowledge indexes")
    indexes.add_argument("operation", choices=("sync", "status"), help="sync configured sources or report offline readiness")
    indexes.add_argument("--config", required=True)
    indexes.add_argument("--name", help="one knowledge table (default: all configured tables)")
    instance = commands.add_parser("serve-instance", help="run one configured local Ollama server in the foreground")
    instance.add_argument("name", help="instance name from the configuration")
    instance.add_argument("--config", required=True)
    for action, help_text in (("usage", "show metered answers and token use by fixed partner"),
                              ("balance", "show remaining input and output tokens by fixed partner"),
                              ("credit", "add tokens once to one fixed partner's local balance")):
        meter = commands.add_parser(action, help=help_text, allow_abbrev=False)
        meter.add_argument("--config", required=True)
        meter.add_argument("--json", action="store_true", help="show the local ledger summary as JSON")
        if action == "credit":
            meter.add_argument("partner", metavar="NAME", help="configured customer name or full public key")
            meter.add_argument("--id", required=True, help="unique top-up reference. Reuse the same ID if retrying")
            for side in ("input", "output"):
                meter.add_argument("--" + side, dest=side + "_tokens", type=_credit_amount, default=0, metavar="N",
                                   help="number of %s tokens to add" % side)
        else:
            meter.add_argument("--partner", metavar="NAME", help="show one customer by name or full public key")
    checked = commands.add_parser("doctor", help="check the configuration, the home, its partners and routes, Ollama and the queue")
    checked.add_argument("--config", required=True)
    checked.add_argument("--probe", action="store_true", help="test the answer model, active embedding models and selector")
    running = commands.add_parser("run", help="answer the partners' questions until stopped")
    running.add_argument("--config", required=True)
    for command in (checked, running):
        command.add_argument("--keep-alive", type=_keep_alive, metavar="TIME",
                             help="override keep_alive for this command only. -1 keeps the model loaded (default), "
                                  "0 unloads after a call. Also accepts seconds or a duration such as 30m")
    asking = commands.add_parser(
        "ask", help="ask a model partner one question and wait for its answer",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Choose a bot for this question:
  aamio-ollama ask --poke https://aamio.at/ask "14 + 19?"
  aamio-ollama ask --poke KEY "14 + 19?"
  aamio-ollama ask --poke 'https://poke.aamio.at/PREFIX#key=KEY' "14 + 19?"
  aamio-ollama ask model "14 + 19?"

The first command selects our optional default. You trust aamio.at to choose
the key. For your own open bot, copy its public key or full poke link from
aamio-ollama doctor --config partner.toml before starting the worker.
For a saved partner like model, omit --poke. Repeat the first command to
switch back. No global changes and no fallback to our bot on failure.""")
    asking.add_argument("partner", help="a partner name or key. With --poke, supply a public key, full poke link or https://aamio.at/ask")
    asking.add_argument("question")
    asking.add_argument("--home", help="the asking home (default: AAMIO_HOME, or aamio's own default)")
    asking.add_argument("--host", help="the aamio service (default: aamio.at)")
    asking.add_argument("--board", help="with --poke, the board the poke is posted on (default: AAMIO_BOARD, or the public board with the "
                                         "public service). With --host it must be named")
    asking.add_argument("--id", help="recover a saved answer or retry the same question after unreachable or no_model. With --poke every run is a new asker, "
                                      "so there it only names the question")
    asking.add_argument("--wait", type=int, default=120, help="seconds to wait for the answer (default 120). Zero still sends a named partner one question")
    asking.add_argument("--every", type=int, default=45, help="seconds between asks under the same id (default 45)")
    asking.add_argument("--json", action="store_true", help="the whole answer as JSON, including a verified usage receipt if supplied")
    asking.add_argument("--verbose", action="store_true", help="say each ask")
    asking.add_argument("--poke", action="store_true",
                        help="ask an open partner from a key and an inbox made for this question: it is poked, and its greeting says where to ask. No home is used")
    args = parser.parse_args(argv)
    if args.command == "share":
        if args.config is not None:
            if args.directory:
                sharing.error("--directory is only for new shares")
            if args.lang is not None:
                sharing.error("--lang is only for new shares. The saved configuration controls an existing bot.")
            return run(args.config)
        from .share_ui import launch
        return launch(args)
    if args.command == "init":
        return init(args)
    if args.command == "knowledge":
        return knowledge_command(args)
    if args.command in ("usage", "balance", "credit"):
        return meter_command(args)
    if args.command == "serve-instance":
        config, error = _config(args.config)
        if error is not None:
            for problem in error.problems:
                print("configuration: " + problem, file=sys.stderr)
            return 2
        return serve(config, args.name)
    if args.command == "doctor":
        return doctor(args.config, args.probe, keep_alive=args.keep_alive)
    if args.command == "run":
        return run(args.config, keep_alive=args.keep_alive)
    return ask(args)

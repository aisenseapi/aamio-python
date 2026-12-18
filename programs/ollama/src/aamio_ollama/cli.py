"""aamio-ollama on the command line: doctor, run and ask.

    aamio-ollama doctor --config partner.toml [--probe] [--keep-alive TIME]
    aamio-ollama run --config partner.toml [--keep-alive TIME]
    aamio-ollama ask --home ASKING_HOME PARTNER "question" [--id ID] [--wait 120] [--json]
    aamio-ollama ask --poke KEY_OR_LINK "question" [--board BOARD] [--wait 120] [--json]
"""

import argparse
from dataclasses import replace
import json
import os
import re
import signal
import sys
import threading
import time

from aamio.client import DEFAULT_BOARD, DEFAULT_HOST
from aamio.crypto import hash_prefix
from aamio.errors import code_of
from aamio.runtime import Runtime

from . import __version__, client, model, protocol
from .config import ConfigError, load
from .door import board_for
from .jobs import Jobs
from .worker import Worker

PROBE = "Reply with one word: ready?"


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
        if keep_alive is not None:
            config = replace(config, keep_alive=keep_alive)
        return config, None
    except ConfigError as error:
        return None, error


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
    info("keep_alive = %s (requested model retention after a call)" % config.keep_alive)
    service = (config.host or os.environ.get("AAMIO_HOST") or DEFAULT_HOST).rstrip("/")
    info("model %s at 127.0.0.1:%d, home %s, HTTPS for listed partners %s"
         % (config.model, config.ollama_port, config.home, "on" if config.allow_https else "off"))
    if config.allowed_keys:
        names = ("AAMIO_LAN_BIND", "AAMIO_LAN_PORT", "AAMIO_LAN_PEERS", "AAMIO_LAN_BROADCAST")
        info("LAN environment overrides: " + (", ".join(name for name in names if name in os.environ) or "none"))
        info("two LAN homes on one machine need different UDP ports, reciprocal peers and a transport binding in each home")

    home = config.home
    if not os.path.isfile(os.path.join(home, "key")):
        bad('%s is not an aamio home with an identity: make it with aamio --home "%s" init, and add the partners there' % (home, home))
    else:
        try:
            rt = Runtime(home=home, host=config.host)
        except Exception as failure:
            rt = None
            if code_of(failure) == "home_in_use":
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
        info("what the model says goes out signed by this home's key, to whoever asked: it reads no files and calls no tools, and it can be wrong")

    try:
        names = model.installed(config.ollama_port)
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
            try:
                text = model.chat(config.ollama_port, config.model, config.system, PROBE, config.model_timeout,
                                  config.num_predict, config.temperature, config.keep_alive, think=config.think)
                ok("the model answered a test question in %.1f s, %d bytes" % (time.monotonic() - began, len(text.encode("utf-8"))))
            except model.ModelError as failure:
                bad("the model did not answer a test question: %s%s" % (failure, ". Ollama's own log says why: a model that cannot load is one cause"
                                                                       if failure.code.startswith("http_5") else ""))

    if os.path.isfile(config.jobs_path):
        jobs = Jobs(config.jobs_path)
        try:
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
        finally:
            jobs.close()
    else:
        info("no queue yet: it is made at the first run")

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
    _stamp("aamio-ollama %s answers as %s with %s on 127.0.0.1:%d, for %d key(s)%s. Ctrl+C stops."
           % (__version__, worker.rt.keys.public, config.model, config.ollama_port, len(config.allowed_keys),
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
    request_id = args.id or protocol.new_id()
    notes = []
    if args.id:
        # The partner knows a question by the key that asked and the id, and every run here asks as a new key.
        print("with --poke every run asks as a new key, so --id names this question and does not get the answer to an earlier run",
              file=sys.stderr)
    try:
        key = client.poke_key(args.partner)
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


def ask(args):
    if args.poke:
        return ask_open(args)
    try:
        rt = Runtime(home=args.home, host=args.host)
    except Exception as failure:
        print("the asking home could not be opened: %s" % failure, file=sys.stderr)
        return 2
    rt.work_budget = max(1, min(30, args.wait))
    request_id = args.id or protocol.new_id()
    try:
        _stamp("asking %s as %s" % (args.partner, request_id))
        reply = client.ask(rt, args.partner, args.question, request_id=request_id, wait=args.wait, every=args.every,
                           log=_stamp if args.verbose else None, retry=args.id is not None)
    except ValueError as failure:
        print(str(failure), file=sys.stderr)
        return 2
    finally:
        rt.close()
    if reply is None:
        print("no answer within %d s. The outcome is unknown. Check the link, the partner's allowed keys and both routes. "
              "Ask again with --id %s and the same text to recover a saved answer." % (args.wait, request_id), file=sys.stderr)
        return 4
    if args.json:
        print(json.dumps(reply, ensure_ascii=False))
    else:
        print(protocol.shown(reply["text"] if reply["kind"] == "answer" else "error %s: %s" % (reply["code"], reply["text"])))
    return 0 if reply["kind"] == "answer" else 3


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(prog="aamio-ollama", description="A local Ollama model as an aamio partner.")
    parser.add_argument("--version", action="version", version="aamio-ollama %s" % __version__)
    commands = parser.add_subparsers(dest="command", required=True)
    checked = commands.add_parser("doctor", help="check the configuration, the home, its partners and routes, Ollama and the queue")
    checked.add_argument("--config", required=True)
    checked.add_argument("--probe", action="store_true", help="ask the model one short test question and time it")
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
    asking.add_argument("--wait", type=int, default=120, help="seconds to wait for the answer (default 120)")
    asking.add_argument("--every", type=int, default=45, help="seconds between asks under the same id (default 45)")
    asking.add_argument("--json", action="store_true", help="the whole answer as JSON")
    asking.add_argument("--verbose", action="store_true", help="say each ask")
    asking.add_argument("--poke", action="store_true",
                        help="ask an open partner from a key and an inbox made for this question: it is poked, and its greeting says where to ask. No home is used")
    args = parser.parse_args(argv)
    if args.command == "doctor":
        return doctor(args.config, args.probe, keep_alive=args.keep_alive)
    if args.command == "run":
        return run(args.config, keep_alive=args.keep_alive)
    return ask(args)

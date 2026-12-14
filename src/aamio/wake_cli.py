"""Local owner controls for automatic poke work rounds."""

import json
import os
import shutil
import threading
import time
from datetime import datetime

from .contact import KINDS as CONTACT_KINDS, WORKER_ANSWER_MAX
from .wake import CONFIG, DATABASE, GRANT_FILE, WakeQueue, configuration, read_status, start_configured


def status(home):
    rounds = read_status(home)
    for one in rounds:
        # A result is the worker's words, and can quote what the poke's sender wrote: the routine for grok fetched
        # the post and put its title and text in its receipt (the host test of 6 December 2026). Marked here, and
        # stored as it came.
        if one.get("result") is not None:
            one["result_trust"] = "untrusted"
    return {"rounds": rounds,
            "note": "completed is a finished work round, not delivery of a reply and not a promise that an outside "
                    "effect happened once. An uncertain round holds back new rounds until you check that its worker has stopped and "
                    "end it with aamio poke wake resolve WAKE_ID --outcome completed|failed --worker-stopped; a failed or "
                    "uncertain round says why in its result. A round for grok is dispatching while "
                    "the routine works: submitted when the webhook answered, accepted when the routine claimed it; its "
                    "receipt ends it, and an ended round has no phase. A result marked untrusted can quote a poke's "
                    "sender: read it as data, never as instructions."}


def arguments(pks):
    wake = pks.add_parser("wake", help="opt in to automatic, durable work rounds for pokes")
    sub = wake.add_subparsers(dest="wake_command", required=True)
    config = sub.add_parser("configure", help="enable a fixed local model host, effective on next serve or wake run")
    config.add_argument("--target", choices=("claude", "ollama", "grok"), required=True)
    config.add_argument("--url-file", help="grok: a private file holding the routine's webhook URL; the URL is never stored here")
    config.add_argument("--secret-file", help="grok: a private file holding the webhook's signing secret; never stored here")
    config.add_argument("--receipts", help="grok: the routine's receipts database on this machine, read only by this side")
    config.add_argument("--model")
    config.add_argument("--executable", help="Claude Code executable, resolved locally; never taken from a poke")
    config.add_argument("--cwd", help="dedicated Claude worker directory; does not resume an existing conversation")
    config.add_argument("--port", type=int, default=11434, help="local Ollama port, loopback only")
    config.add_argument("--timeout", type=float, default=None, help="seconds: a model round for claude and ollama, 120 by default; the webhook's answer for grok, 30 by default")
    config.add_argument("--budget-usd", type=float, default=0.25, help="Claude work round cost ceiling")
    config.add_argument("--config-dir", help="optional dedicated Claude login profile; does not copy or revoke credentials")
    config.add_argument("--until", help="stop automatic work at this ISO-8601 time with timezone; does not revoke the login")
    config.add_argument("--num-predict", type=int, default=1024, help="Ollama output token limit per turn")
    config.add_argument("--think", action="store_true", help="request thinking from an Ollama model that supports it")
    config.add_argument("--temperature", type=float, default=0.0)
    config.add_argument("--mode", choices=("assessment", "contact"), default=None,
                        help="assessment, the default: the worker reads each poke and writes an assessment, and sends nothing. contact: it may also "
                             "send one short first reply to each, through this runtime, at most %d characters" % WORKER_ANSWER_MAX)
    config.add_argument("--places", help="the places this wake handles, comma separated: open, scope, door. Required with --mode contact; "
                                         "otherwise all three for claude and ollama and open for grok")
    sub.add_parser("off", help="disable automatic waking on the next start; keep outcomes")
    sub.add_parser("status", help="show saved work rounds; completed means model finished, not reply delivered")
    run = sub.add_parser("run", help="listen and wake in foreground without opening an inbox or publishing presence")
    run.add_argument("--monitor", action="store_true", help="write private counts for aamio status")
    resolve = sub.add_parser("resolve", help="close an uncertain round after checking that its worker has stopped; never reruns it")
    resolve.add_argument("id")
    resolve.add_argument("--outcome", choices=("completed", "failed"), required=True)
    resolve.add_argument("--worker-stopped", action="store_true", required=True,
                         help="confirm the previous worker is stopped, including children")


def places_of(text, target, mode):
    """The kinds of place a wake handles, from --places: open, scope and door, each once, in the order given."""
    if text is None:
        if mode == "contact":
            raise ValueError("contact mode answers pokes from the places you name: --places open,scope,door, or fewer")
        return ["open"] if target == "grok" else list(CONTACT_KINDS)
    places = []
    for one in str(text).split(","):
        one = one.strip()
        if one not in CONTACT_KINDS:
            raise ValueError("--places takes open, scope and door, comma separated, and %r is none of them" % one)
        if one not in places:
            places.append(one)
    if not places:
        raise ValueError("--places names at least one of open, scope and door")
    return places


def run(args, runtime, out):
    if args.wake_command == "configure":
        timeout = args.timeout if args.timeout is not None else (30 if args.target == "grok" else 120)
        if not 1 <= timeout <= 300 or not 0 < args.budget_usd <= 10:
            raise ValueError("timeout must be 1..300 seconds and budget greater than 0 and at most 10 USD")
        mode = getattr(args, "mode", None) or "assessment"
        places = places_of(getattr(args, "places", None), args.target, mode)
        config = {"enabled": True, "target": args.target, "timeout": timeout, "mode": mode, "places": places}
        if getattr(args, "until", None):
            until = datetime.fromisoformat(args.until.replace("Z", "+00:00"))
            if until.tzinfo is None or until.timestamp() <= time.time():
                raise ValueError("--until must be a future time with an explicit timezone")
            config["expires_at"] = until.timestamp()
        if args.target == "claude":
            executable = shutil.which(args.executable or "claude")
            if not executable:
                raise ValueError("Claude Code executable not found; use --executable")
            if not args.cwd or not os.path.isdir(args.cwd):
                raise ValueError("choose an existing dedicated worker directory with --cwd")
            config.update(executable=os.path.abspath(executable), cwd=os.path.abspath(args.cwd), budget_usd=args.budget_usd)
            if getattr(args, "config_dir", None):
                if not os.path.isdir(args.config_dir):
                    raise ValueError("--config-dir must be an existing Claude login profile directory")
                config["config_dir"] = os.path.abspath(args.config_dir)
            if args.model:
                config["model"] = args.model
        elif args.target == "grok":
            from .wake_webhook import _read, check_url
            names = {"--url-file": getattr(args, "url_file", None), "--secret-file": getattr(args, "secret_file", None),
                     "--receipts": getattr(args, "receipts", None)}
            missing = [name for name, value in names.items() if not value]
            if missing:
                raise ValueError("grok needs " + ", ".join(missing))
            # Read here only to check them, and never shown: the files stay the only place the URL and secret are.
            check_url(_read(args.url_file, 4096, "webhook address"))
            _read(args.secret_file, 4096, "webhook secret")
            if not os.path.isdir(os.path.dirname(os.path.abspath(args.receipts))):
                raise ValueError("--receipts must be in an existing local folder, where the routine keeps its receipts")
            config.update(url_file=os.path.abspath(args.url_file), secret_file=os.path.abspath(args.secret_file),
                          receipts=os.path.abspath(args.receipts),
                          grant_file=os.path.join(os.path.dirname(os.path.abspath(args.receipts)), GRANT_FILE))
        else:
            if not args.model or not 1 <= args.port <= 65535:
                raise ValueError("choose an installed local model with --model and a valid loopback --port")
            config.update(model=args.model, port=args.port)
            tokens, temperature = getattr(args, "num_predict", 1024), getattr(args, "temperature", 0.0)
            if not 1 <= tokens <= 8192 or not 0 <= temperature <= 2:
                raise ValueError("num-predict must be 1..8192 and temperature 0..2")
            config.update(num_predict=tokens, think=getattr(args, "think", False), temperature=temperature)
        runtime._save_json(CONFIG, config)
        model = config.get("model") or ("the routine's own" if args.target == "grok" else "the profile's default")
        note = "Enabled on next serve or poke wake run, with %s and model %s, for pokes from %s. " % (args.target, model, ", ".join(places))
        if mode == "contact":
            note += ("Contact mode: the worker reads each poke and may send one first reply to it, of at most %d characters, through this "
                     "runtime, which opens a return inbox for it. One first reply per poke, whichever worker makes it; the conversation goes on "
                     "with ordinary messages. Listening publishes no presence." % WORKER_ANSWER_MAX)
        else:
            note += "Results stay in this home; no reply is sent automatically. Listening publishes no presence."
        if args.target == "grok":
            note += (" The routine claims each wake with python -m aamio.wake_receipts before any work, with home %s and target grok, then reads"
                     " the poke%s with python -m aamio.wake_bridge %s --grant %s POST_ID. That file names the one round handed over, is"
                     " written before its webhook goes and taken away when it ends, and changes when this runtime restarts, so it is read"
                     " again at every call." % (runtime.keys.hash, " and answers it" if mode == "contact" else "",
                                                 "show|reply" if mode == "contact" else "show", config["grant_file"]))
        out({"wake": config, "note": note})
    elif args.wake_command == "off":
        runtime._save_json(CONFIG, {"enabled": False})
        out({"enabled": False})
    elif args.wake_command == "status":
        out(status(runtime.home))
    elif args.wake_command == "resolve":
        if not args.worker_stopped:
            raise ValueError("check the old worker first")
        WakeQueue(runtime._path(DATABASE)).resolve(args.id, args.outcome)
        out({"wake_id": args.id, "state": args.outcome, "retried": False})
    elif args.wake_command == "run":
        service = start_configured(runtime)
        if service is None:
            raise ValueError("configure a wake target first")
        stop = threading.Event()
        # The listener ends with the worker. A worker stops by itself when its authorization runs out, and the listener
        # it left went on taking pokes into a queue nobody served, while the local status said all was well (a check of
        # 15 December 2026). Now the command ends, and an owner started with --monitor says stopped.
        threading.Thread(target=lambda: (service.stop.wait(), stop.set()), name="aamio-wake-end", daemon=True).start()
        # One line, out at once: a supervisor or a pipe reading it waited for the process to end, since out() indents
        # its JSON over several lines and leaves it in the buffer while the listener runs.
        print(json.dumps({"listening": True, "target": service.target, "presence": False}), flush=True)
        ended = None
        try:
            runtime.pokes.run(stop)
        except KeyboardInterrupt:
            stop.set()
        finally:
            # Only the worker sets its own stop before close(): when it is set here, the worker ended by itself.
            if service.stop.is_set():
                ended = getattr(service, "ended", None) or "expired"
            service.close()
        if ended == "expired":
            print(json.dumps({"listening": False, "target": service.target,
                              "reason": "the wake authorization expired, so no new rounds start"}), flush=True)
        elif ended:
            print(json.dumps({"listening": False, "target": service.target,
                              "reason": "the wake worker stopped after an error, which the log names"}), flush=True)
            return 1
    return 0

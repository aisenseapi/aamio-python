"""Host commands for explicit Files v2 transfers over an existing sealed binding."""
import inspect
import json
from pathlib import Path
import sqlite3
import sys

from aamio import addons
from aamio.runtime import Runtime

from ..transfer import TransferError
from .client import Sender
from .journal import Receiver, history
from .protocol import CHUNK, HASH, MAX_FILE, Refusal, folder, require
from .route import Route


def arguments(modes, send, receive):
    send.add_argument("--single-attempt", action="store_true",
                      help="v2, ett lokalt forsøk per melding. En del som er sendt kan fortsatt komme frem.")
    send.add_argument("--v2", action="store_true", help="tilby en gjenopptakbar fil på en forseglet transport")
    receive.add_argument("--v2", action="store_true", help="ta imot v2 fra én partner etter reglene i --allow")
    receive.add_argument("--allow", action="append", help="v2, tillat lagring etter lokalt filnavnmønster, kan gjentas")
    receive.add_argument("--max-bytes", type=int, help="v2, største tillatte fil i byte (standard 1048576)")
    resume = modes.add_parser("resume", allow_abbrev=False, help="v2, fortsett en avtalt overføring med samme ID og fil")
    resume.add_argument("--single-attempt", action="store_true")
    status = modes.add_parser("status", help="v2, spør mottakeren om lagring eller neste del")
    listing = modes.add_parser("list", help="v2, vis siste lokalt observerte status uten nett")
    sync = modes.add_parser("sync", allow_abbrev=False, help="v2, forhåndsvis eller kopier bare nye filer fra én mappe")
    sync.add_argument("--single-attempt", action="store_true")
    for cmd in (send, sync):
        cmd.add_argument("--chunk", type=int, help="v2, 512–8192 byte per del (standard 8192)")
    for cmd in (resume, sync):
        cmd.add_argument("--max-seconds", type=int, default=600,
                         help="maks. beregnet sendetid per fil, inkludert alle deler (standard 600)")
    for cmd in (resume, status, listing, sync):
        cmd.add_argument("partner")
    for cmd in (send, resume):
        cmd.add_argument("--pause-after", type=int, help="v2, stopp etter dette antallet godkjente deler")
    resume.add_argument("file", type=Path)
    resume.add_argument("id", help="opprinnelig overførings-ID")
    status.add_argument("id")
    sync.add_argument("directory", type=Path)
    sync.add_argument("--select", required=True, action="append", help="filnavnmønster, kan gjentas")
    sync.add_argument("--plan-sha256", metavar="HEX",
                      help="med --apply, krev samme utvalg, partner og handlinger som ved forhåndsvisningen")
    action = sync.add_mutually_exclusive_group()
    action.add_argument("--dry-run", action="store_true", help="del navn, størrelse og SHA-256 med partneren uten å sende filinnhold (standard)")
    action.add_argument("--apply", action="store_true", help="kontroller og overfør bare nye filer")


def selected(args, parser):
    if getattr(args, "single_attempt", False):
        if args.mode == "send" and not args.v2:
            parser.error("--single-attempt krever --v2")
        if "local_send_until" not in inspect.signature(Runtime.send).parameters:
            parser.error("--single-attempt krever en kjerne med local_send_until")
    if args.mode in ("send", "receive") and not args.v2:
        if any(getattr(args, k, None) is not None for k in ("chunk", "pause_after", "allow", "max_bytes")):
            parser.error("--chunk, --pause-after, --allow og --max-bytes krever --v2.")
        return False
    channel_args = ("reply_to", "handover_to", "ttl")
    if (args.channel != "inbox" or args.log is not None or getattr(args, "accept_if", []) or
            getattr(args, "open_channel", False) or any(getattr(args, k, None) is not None for k in channel_args)):
        parser.error("v2 bruker forseglet transport, egen journal og --allow. Fjern v1-valgene.")
    if args.mode == "receive":
        if not args.allow:
            parser.error("--v2 krever en uttrykkelig regel med --allow")
        if args.max_bytes is None:
            args.max_bytes = MAX_FILE
        if not 0 <= args.max_bytes <= MAX_FILE:
            parser.error(f"--max-bytes må være mellom 0 og {MAX_FILE}")
    if getattr(args, "apply", False) and args.plan_sha256 is None:
        parser.error("--apply krever --plan-sha256 fra en forhåndsvisning med samme utvalg")
    if getattr(args, "plan_sha256", None) is not None:
        if not args.apply or not HASH.fullmatch(args.plan_sha256):
            parser.error("--plan-sha256 krever --apply og 64 små heksadesimale tegn fra forhåndsvisningen")
    if getattr(args, "chunk", None) is not None and not 512 <= args.chunk <= CHUNK:
        parser.error("--chunk må være mellom 512 og 8192")
    if getattr(args, "max_seconds", 600) < 1:
        parser.error("--max-seconds må være minst 1")
    if getattr(args, "pause_after", None) is not None and args.pause_after < 1:
        parser.error("--pause-after må være minst 1")
    return True


def report(event):
    print(json.dumps(event, ensure_ascii=True), file=sys.stderr, flush=True)


def run(args):
    home = folder(args.home.expanduser())
    require((home / "key").is_file(), "existing_home_required")
    require(any(getattr(m, "NAME", None) == "files" for m in addons.loaded(str(home))), "enable_files")
    runtime = Runtime(home=str(home), archive=False)
    try:
        peer = runtime.partner_by_key(args.partner) or runtime.partner_by_name(args.partner)
        require(peer, "unknown_partner")
        if args.mode == "list":
            return {"state": "ok", "local": history(home, runtime.whoami()["key"], peer["key"])}
        route = Route(runtime, peer, args.timeout, getattr(args, "max_seconds", 600))
        if args.mode == "receive":
            receiver = Receiver(args.directory, route.own, route.peer, args.allow, args.max_bytes)
            require(not receiver.root.is_relative_to(home), "choose_separate_destination")
            report({"state": "ready", "via": route.limits["via"]})
            return route.serve(receiver)
        route.link.single_attempt = getattr(args, "single_attempt", False)
        sender = Sender(route, home, report)
        if args.mode in ("send", "resume"):
            resume = args.id if args.mode == "resume" else None
            result = sender.send(args.file, resume, getattr(args, "chunk", None) or CHUNK, args.pause_after)
        elif args.mode == "status":
            result = sender.lookup(args.id)
        else:
            result = sender.sync(args.directory, args.select, args.apply, args.chunk or CHUNK, args.plan_sha256)
        if result.get("state") == "paused" or (args.mode == "status" and result.get("state") == "partial"):
            # A pause is not the end, and neither is a status that says the transfer can go on: the receiver waits for
            # status and resume until its own --timeout, as it does for a sender that stops without a word. Both closed
            # it, and resume got no answer, code 4, until a new receiver was started (field round 3, 16 December 2026).
            return result
        try:
            route.finish()
        except (TransferError, OSError, RuntimeError, LookupError, ValueError):
            report({"warning": "receiver_close_unconfirmed"})
        return result
    finally:
        runtime.close()


def execute(args):
    try:
        result = run(args)
    except Refusal as exc:
        result = {"state": "unknown" if str(exc) == "unknown" else "refused", "reason": str(exc)}
    except (TransferError, OSError, RuntimeError, LookupError, ValueError, sqlite3.Error) as exc:
        result = {"state": "unknown", "detail": str(exc)}
    if result["state"] == "quota" or any(row.get("state") == "quota" for row in result.get("files", [])):
        report({"warning": "quota", "hint": "Bruk list for lokale ID-er og status for å spørre mottakeren. "
                "Fullfør en åpen overføring med resume og samme ID før et nytt tilbud."})
    print(json.dumps(result, ensure_ascii=True), flush=True)
    if result["state"] in ("ok", "closed", "saved", "paused", "partial"):
        return 0
    return 4 if result["state"] in ("storage_error", "unknown") else 2

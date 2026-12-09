"""Terminal host for one file transfer. All wire traffic goes through the normal AAMIO runtime."""
import argparse
from collections import deque
import hashlib
import json
from pathlib import Path
import os
import re
import subprocess
import sys
import tempfile
import time

from . import accept_rules
from .translog import TransferLog

ADDRESS = re.compile(r"[a-z2-7]{20}")
NO_LOG = TransferLog(None)


class TransferError(Exception):
    pass


class ChannelGone(TransferError):
    """The channel read here has ended at the service: expired, swept, or replaced by another thread. Exit code 3."""


class Reader:
    """One channel the link reads, with a cursor of its own."""
    def __init__(self, channel, after, instance):
        self.channel = channel
        self.after = after
        self.instance = instance


def compact(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


class Addon:
    """Invoke the enabled contract-2 add-on, with its normal argument parsing and deadline."""
    def __init__(self, home):
        self.home = str(home)

    def call(self, command, *arguments):
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        child = subprocess.run([sys.executable, "-m", "aamio", "--home", self.home,
                                "addon", "files", command, *map(str, arguments)],
                               capture_output=True, encoding="utf-8", env=env, timeout=40)
        try:
            response = json.loads(child.stdout)
        except ValueError:
            raise TransferError(child.stderr.strip() or "Fikk ikke JSON fra tillegget. Er files aktivert?") from None
        if child.returncode:
            raise TransferError(response.get("fix") or response.get("error") or "Tillegget avslo kallet.")
        return response


class Link:
    def __init__(self, runtime, partner, channel, timeout, address=None):
        peer = runtime.partner_by_key(partner) or runtime.partner_by_name(partner)
        if not peer:
            raise TransferError("Ukjent partner. Registrer den bekreftede offentlige nøkkelen med aamio partner add.")
        self.runtime = runtime
        self.partner = peer["name"]
        self.key = peer["key"]
        if runtime._bound_partner(self.key):
            raise TransferError("Partneren bruker en lokal transport. Denne versjonen støtter AAMIO-innbokser over HTTP(S).")
        if address and runtime.peers.get(address) != self.key:
            raise TransferError("Svaradressen er ikke bekreftet for denne partneren. Les først det signerte svaret fra poken.")
        self.address = address
        self.timeout = timeout
        self.pending = deque()
        # The inbox is the runtime's, and the runtime renews it before it expires: a new address,
        # while the old one is read on until it ends, since a partner may have written there already.
        self.follows_inbox = channel.label == "inbox"
        after, instance = channel.after, channel.instance
        # A file reader has its own cursor. Chat and other add-ons keep theirs.
        slot = hashlib.sha256((self.key + "\n" + channel.label).encode()).hexdigest()
        self.checkpoint = "files-received-" + slot + ".json"
        path = Path(runtime.home_file(self.checkpoint))
        if path.is_file():
            saved = json.loads(path.read_text(encoding="utf-8-sig"))
            if saved["w"] == channel.w and (instance is None or saved["instance"] == instance):
                instance = saved["instance"]
                after = max(after, saved["seq"])
        self.readers = [Reader(channel, after, instance)]

    @property
    def channel(self):
        """The newest channel read: the one answers are asked to come to."""
        return self.readers[-1].channel

    def keep_inbox(self):
        """Follows the runtime's inbox when it renews it, and reads the old one beside it until it ends."""
        if not self.follows_inbox:
            return
        current = self.runtime.ensure_inbox()
        if current.w == self.channel.w:
            return
        self.readers.append(Reader(current, current.after, current.instance))
        self.runtime.publish_presence(force=True)
        print(f"Innboksen er fornyet, med ny adresse {current.w}. Den gamle leses til den går ut.",
              file=sys.stderr, flush=True)

    @staticmethod
    def ended(reader, status, page):
        """What to tell the owner when the service says the channel has ended, or None while it holds."""
        channel = reader.channel
        if status == 410:
            why = "er utløpt"
        elif status == 200 and isinstance(page, dict) and (
                page.get("exists") is False or page.get("reset")
                or reader.instance and page.get("instance") != reader.instance
                or channel.created_at and page.get("created_at") != channel.created_at):
            why = "finnes ikke lenger hos tjenesten, eller er erstattet av en annen tråd"
        else:
            return None
        if channel.label == "inbox":
            return f"Innboksen ({channel.w}) {why}. Start på nytt, så får du en ny innboks."
        return (f"Kanalen {channel.label} ({channel.w}) {why}. Åpne en ny med receive --open-channel, "
                "og gi partneren den nye adressen.")

    def send(self, frame):
        if self.address is None:
            # Resolve the selected full key, even if an alias looks like another address.
            self.address, _ = self.runtime.address_for(self.runtime.partner_by_key(self.key))
        sent = self.runtime._send(self.address, self.key, None, "aamio-files " + frame["kind"],
                                  {"files": frame}, reply_to=self.channel.w)
        if sent.get("status") == "working":
            end = time.monotonic() + self.timeout
            while time.monotonic() < end:
                status = self.runtime.outbox[sent["message_id"]]["status"]
                if status == "delivered":
                    return
                if status not in {"working", "sending"}:
                    break
                time.sleep(0.25)
            raise TransferError(f"AAMIO har ikke bekreftet {frame['kind']}. Kontroller aamio outbox før nytt forsøk.")

    def read_batch(self, end):
        outcome = "empty"
        for reader in list(self.readers):
            newest = reader is self.readers[-1]
            # Only the newest channel is waited on; an older one is looked at in passing.
            wait = min(3, max(0, int(end - time.monotonic()))) if newest else 0
            status, page = self.runtime.client.read(reader.channel.w, reader.channel.read_key,
                                                   reader.after, wait=wait, limit=32)
            if status == 429:
                return "limit"
            why = self.ended(reader, status, page)
            if why is not None:
                if not newest:
                    # A renewed inbox's old address has run out: nothing more can come there.
                    self.readers.remove(reader)
                    continue
                raise ChannelGone(why)
            if status != 200 or not isinstance(page, dict) or not isinstance(page.get("messages"), list):
                raise TransferError(f"Kunne ikke lese filkanalen (HTTP {status}).")
            reader.instance = page.get("instance")
            for raw in page["messages"]:
                if not isinstance(raw, dict):
                    continue
                seq = raw.get("seq")
                if type(seq) is not int or seq <= reader.after:
                    continue
                reader.after = seq
                if raw.get("from") == self.key and raw.get("verified") is True:
                    self.pending.append(dict(self.runtime._read_entry(reader.channel, raw), _reader=reader))
            if page["messages"]:
                outcome = "messages"
        return outcome

    def wait(self, kinds, seconds, agreement=None):
        end = time.monotonic() + seconds
        backoff = 0.5
        while time.monotonic() < end:
            if not self.pending:
                self.keep_inbox()
                if "offer" in kinds and self.follows_inbox:
                    # The runtime handles the refresh interval and backs off on refusal.
                    self.runtime.publish_presence()
                outcome = self.read_batch(end)
                if outcome != "messages":
                    delay = backoff if outcome == "limit" else 0.25
                    time.sleep(min(delay, max(0, end - time.monotonic())))
                backoff = min(8, backoff * 2) if outcome == "limit" else 0.5
                continue
            entry = self.pending.popleft()
            reader = entry.get("_reader") or self.readers[-1]
            if (entry.get("verified") is not True or entry.get("encrypted") is not True
                    or entry.get("signed") is not True or entry.get("replay")
                    or entry.get("replay_unknown") or entry.get("from_key") != self.key):
                continue
            body = entry.get("body")
            data = body.get("data") if isinstance(body, dict) else None
            frame = data.get("files") if isinstance(data, dict) else None
            if (not isinstance(frame, dict) or type(frame.get("v")) is not int or frame["v"] != 1
                    or frame.get("kind") not in kinds):
                continue
            if agreement and (frame.get("id") != agreement["id"] or frame.get("sha256") != agreement["sha256"]):
                continue
            if frame["kind"] not in ("offer", "data") and set(frame) != {"v", "kind", "id", "sha256"}:
                continue
            reply = body.get("reply_to")
            if (not isinstance(reply, str) or not re.fullmatch(r"[a-z2-7]{20}", reply)
                    or self.runtime.peers.get(reply, self.key) != self.key):
                continue
            self.address = reply
            if frame["kind"] == "offer":
                self.runtime.save_json(self.checkpoint, {"w": reader.channel.w, "instance": reader.instance, "seq": entry["seq"]})
            return frame
        raise TransferError("Tidsavbrudd i påvente av " + "/".join(kinds) + ". Kontroller begge terminalene.")


def response(kind, agreement):
    return {"v": 1, "kind": kind, "id": agreement["id"], "sha256": agreement["sha256"]}


def send_file(link, addon, path, timeout, log=NO_LOG):
    path = path.resolve(strict=True)
    offer = addon.call("offer", path)
    try:
        link.send(offer)
    except LookupError as error:
        raise TransferError(f"Fant ingen bekreftet rute til {link.partner}. Tilbudet ble ikke sendt. {error}") from error
    log.event("offer_sent", offer)
    print(f"Tilbud sendt til {link.partner}: {offer['name']} ({offer['size']} byte), overføring {offer['id']}.", flush=True)
    decision = link.wait(("accept", "decline"), timeout, offer)
    if decision["kind"] == "decline":
        log.event("declined_by_peer")
        print("Mottakeren avslo. Ingen filinnhold sendt.")
        return False
    log.event("accepted")
    try:
        packet = addon.call("pack", path, compact(offer))
    except (TransferError, OSError):
        link.send(response("cancel", offer))
        raise
    link.send(packet)
    log.event("data_sent")
    try:
        result = link.wait(("saved", "failed"), timeout, offer)
    except (TransferError, OSError, RuntimeError) as e:
        raise TransferError(f"Filinnholdet ble sendt. Lagring er ubekreftet. {e}") from e
    if result["kind"] == "failed":
        log.event("failed_by_peer")
        raise TransferError("Mottakeren klarte ikke å lagre og kontrollere filen.")
    log.event("saved_receipt")
    print(f"Mottatt av {link.partner}: {offer['name']}  SHA-256 {offer['sha256']}")
    return True


def receive_file(link, addon, directory, timeout, confirm=input, rules=(), log=NO_LOG):
    directory = directory.resolve(strict=True)
    if not directory.is_dir():
        raise TransferError("Velg en eksisterende mottaksmappe.")
    print(f"Venter på filtilbud fra {link.partner} ...", flush=True)
    offer = addon.call("inspect", compact(link.wait(("offer",), timeout)))
    log.event("offer_received", offer)
    print(f"Avsender: {link.partner} ({link.key})\nOverføring: {offer['id']}\n"
          f"Fil: {offer['name']} ({offer['size']} byte)\n"
          f"SHA-256: {offer['sha256']}\nMål: {directory / offer['name']}", flush=True)
    if rules:
        # The owner's own rules answer in place of the question; an offer none of them fits is declined.
        approved, why = accept_rules.decide(rules, offer)
        print(("Godtatt: " if approved else "Avslått: ") + why, flush=True)
    else:
        why = "spørsmålet på terminalen"
        try:
            approved = confirm("Lagre filen? Skriv ja for å godta: ").strip().casefold() == "ja"
        except EOFError:
            approved = False
    log.event("approved" if approved else "declined", rule=why)
    if not approved:
        link.send(response("decline", offer))
        print("Avslått.")
        return False
    link.send(response("accept", offer))
    packet = link.wait(("data", "cancel"), timeout, offer)
    if packet["kind"] == "cancel":
        log.event("cancelled_by_peer")
        raise TransferError("Avsenderen avbrøt før filinnholdet ble sendt.")
    try:
        with tempfile.TemporaryDirectory(prefix="aamio-files-") as folder:
            local_packet = Path(folder, "packet.json")
            local_packet.write_text(compact(packet), encoding="utf-8")
            stored = addon.call("save", compact(offer), local_packet, directory)
    except (TransferError, OSError):
        link.send(response("failed", offer))
        raise
    log.event("saved_local", path=stored["path"])
    print("Lagret og kontrollert:", stored["path"], flush=True)
    link.send(stored["receipt"])
    log.event("receipt_sent")
    return True


def open_channel(runtime, partner, ttl, handover_to=None):
    """A channel only the partner may write to, its address handed over sealed and signed when handover_to names where."""
    peer = runtime.partner_by_key(partner) or runtime.partner_by_name(partner)
    if not peer:
        raise TransferError("Ukjent partner. Registrer den bekreftede offentlige nøkkelen med aamio partner add.")
    opened = runtime.open_channel_with(peer["key"], ttl, "files-%d" % int(time.time()), handover_to)
    channel = runtime.channels[opened["label"]]
    until = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(channel.expire_at))
    print(f"Kanal åpnet for {peer['name']}: {channel.label}, adresse {channel.w}, utløper {until}.", flush=True)
    if handover_to:
        print(f"Adressen er sendt forseglet og signert til {handover_to}.", flush=True)
    else:
        print("Adressen er ikke sendt til noen. aamio bruker en adresse bare når den kommer i en signert melding, "
              "så gi den med --handover-to, eller på en annen måte partneren kan bruke.", flush=True)
    return channel


def run():
    from aamio import addons
    from aamio.runtime import Runtime, home_dir
    parser = argparse.ArgumentParser(prog="aamio-files", description="Send én liten fil eller godkjenn ett filtilbud fra en bekreftet AAMIO-partner.")
    parser.add_argument("--home", type=Path, default=Path(home_dir()))
    parser.add_argument("--channel", default="inbox", help="egen mottakskanal, for eksempel kanalen fra en poke")
    parser.add_argument("--timeout", type=int, default=180, help="sekunder per ventefase (standard 180)")
    parser.add_argument("--log", type=Path, metavar="FIL",
                        help="skriv én JSON-linje per hendelse i overføringen til denne fila; uten valget skrives ingen logg")
    modes = parser.add_subparsers(dest="mode", required=True)
    send = modes.add_parser("send", help="tilby en fil til en partner")
    send.add_argument("partner")
    send.add_argument("file", type=Path)
    send.add_argument("--reply-to", help="partnerens kjente skriveadresse fra et bekreftet poke-svar")
    receive = modes.add_parser("receive", help="vent på tilbud og bekreft på terminalen")
    receive.add_argument("partner")
    receive.add_argument("directory", type=Path)
    receive.add_argument("--accept-if", action="append", default=[], metavar="REGEL",
                         help="godta uten spørsmål når tilbudet passer, for eksempel name=rapport-*.txt,max-bytes=4096 "
                              "eller sha256=…; kan gis flere ganger, og et tilbud ingen regel passer, avslås")
    receive.add_argument("--open-channel", action="store_true",
                         help="åpne en ny kanal bare partneren kan skrive til, og vent på tilbudet der")
    receive.add_argument("--ttl", type=int, help="levetiden til kanalen fra --open-channel, 30 til 3600 sekunder (standard 1800)")
    receive.add_argument("--handover-to", metavar="ADRESSE",
                         help="med --open-channel: send kanalens adresse forseglet og signert til denne skriveadressen")
    args = parser.parse_args()
    if args.timeout < 1 or args.timeout > 3600:
        parser.error("--timeout må være mellom 1 og 3600 sekunder")
    rules = []
    if args.mode == "receive":
        try:
            rules = accept_rules.parse_rules(args.accept_if)
        except ValueError as error:
            parser.error(str(error))
        if args.open_channel and args.channel != "inbox":
            parser.error("--open-channel åpner en kanal selv, så den kan ikke brukes sammen med --channel")
        if not args.open_channel and (args.ttl is not None or args.handover_to is not None):
            parser.error("--ttl og --handover-to brukes bare sammen med --open-channel")
        if args.ttl is not None and not 30 <= args.ttl <= 3600:
            parser.error("--ttl må være mellom 30 og 3600 sekunder")
        if args.handover_to is not None and not ADDRESS.fullmatch(args.handover_to):
            parser.error("--handover-to er en skriveadresse: 20 tegn fra a-z og 2-7")
    home = args.home.expanduser().resolve()
    if not (home / "key").is_file():
        parser.error("Velg et eksisterende AAMIO-hjem. Kjør aamio init før første bruk.")
    if "aamio-files" not in [n.lower().replace("_", "-") for n in addons.enabled(str(home))]:
        parser.error("Aktiver først tillegget i dette hjemmet med aamio addon enable files.")
    runtime = Runtime(home=str(home))
    try:
        addon = Addon(home)
        if args.mode == "receive" and args.open_channel:
            channel = open_channel(runtime, args.partner, 1800 if args.ttl is None else args.ttl, args.handover_to)
        elif args.channel == "inbox":
            channel = runtime.ensure_inbox()
            runtime.publish_presence(force=True)
        else:
            channel = runtime.channels.get(args.channel)
            if channel is None or channel.gone or channel.muted or channel.expire_at <= time.time():
                raise TransferError("Den valgte kanalen er ukjent, utløpt eller inaktiv.")
        link = Link(runtime, args.partner, channel, args.timeout, getattr(args, "reply_to", None))
        log = TransferLog(args.log, args.mode, link.partner, link.key)
        log.event("start", channel=channel.label)
        try:
            if args.mode == "send":
                ok = send_file(link, addon, args.file, args.timeout, log=log)
            else:
                ok = receive_file(link, addon, args.directory, args.timeout, rules=rules, log=log)
        except BaseException as error:
            log.event("error", error=error.__class__.__name__, detail=str(error)[:300])
            raise
        log.event("end", ok=bool(ok))
        return 0 if ok else 2
    finally:
        runtime.release()


def main():
    try:
        return run()
    except ChannelGone as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except (TransferError, ValueError, LookupError, OSError, RuntimeError, subprocess.TimeoutExpired, ImportError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Avbrutt.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

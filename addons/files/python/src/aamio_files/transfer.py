"""Terminal host for one file transfer. All wire traffic goes through the normal AAMIO runtime."""
import argparse
import base64
from collections import deque
import hashlib
import json
import math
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
# Over a transport: the most content counted for each of the small messages (offer, accept, saved), and the most
# seconds a transfer may take there unless the owner gives more with --max-seconds.
SMALL_CONTENT = 512
MAX_SECONDS = 600
# The add-on's refusals, by reason, as the terminal says them.
REFUSED = {
    "file_limit": "Velg en vanlig fil på høyst 16384 byte.",
    "invalid_name": "Bruk et kort filnavn med bokstaver, sifre, mellomrom, punktum, bindestrek eller understrek.",
    "invalid_offer": "Tilbudet er ikke et gyldig tilbud i versjon 1 på høyst 16384 byte.",
    "content_changed": "Innholdet stemmer ikke med tilbudet som ble godtatt. Lag et nytt tilbud.",
    "wrong_transfer": "Datapakken hører ikke til tilbudet som ble godtatt.",
    "bad_length": "Datapakken er ikke hel. Be om den på nytt.",
    "bad_encoding": "Datapakken er ikke gyldig base64. Be om den på nytt.",
    "name_in_use": "Sjekk fila i mottaksmappa, eller velg en annen mappe. Ingen fil ble overskrevet.",
}


class TransferError(Exception):
    pass


class ChannelGone(TransferError):
    """The channel read here has ended at the service: expired, swept, or replaced by another thread. Exit code 3."""


class Refused(TransferError):
    """Stopped before anything was sent, as the medium or the owner's limit says. Exit code 2."""


def carried_size(size):
    """The bytes of content the data message of a file of size bytes takes over a transport: its body as the core
    sends it, with the from, text, data and seen the core writes there."""
    packet = {"v": 1, "kind": "data", "id": "0" * 32, "sha256": "0" * 64, "base64": "A" * (4 * -(-size // 3))}
    body = {"from": "0" * 8, "text": "aamio-files data", "data": {"files": packet}, "seen": "0" * 64}
    return len(json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def frame_of(entry, key, kinds, agreement):
    """The files frame a message carries when it is one this transfer waits for: sealed, signed, verified, from the
    partner's key, of one of kinds and, with an agreement, of the same transfer. None otherwise."""
    if (entry.get("verified") is not True or entry.get("encrypted") is not True
            or entry.get("signed") is not True or entry.get("replay")
            or entry.get("replay_unknown") or entry.get("from_key") != key):
        return None
    body = entry.get("body")
    data = body.get("data") if isinstance(body, dict) else None
    frame = data.get("files") if isinstance(data, dict) else None
    if (not isinstance(frame, dict) or type(frame.get("v")) is not int or frame["v"] != 1
            or frame.get("kind") not in kinds):
        return None
    if agreement and (frame.get("id") != agreement["id"] or frame.get("sha256") != agreement["sha256"]):
        return None
    if frame["kind"] not in ("offer", "data") and set(frame) != {"v", "kind", "id", "sha256"}:
        return None
    return frame


class Reader:
    """One channel the link reads, with a cursor of its own."""
    def __init__(self, channel, after, instance):
        self.channel = channel
        self.after = after
        self.instance = instance
        # The newest message there when the receiver started: an offer at or below it came before, and is passed over.
        self.floor = None


def passed_over(frame):
    print(f"Hoppet over et tilbud som kom før mottaket startet: overføring {frame.get('id')}. "
          "Avsenderen kan sende det på nytt.", flush=True)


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
            # The add-on answers agents in English, over MCP too; on the terminal its refusals are said in Norwegian.
            said = REFUSED.get(response.get("reason"))
            raise TransferError(said or response.get("fix") or response.get("error") or "Tillegget avslo kallet.")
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
            frame = frame_of(entry, self.key, kinds, agreement)
            if frame is None:
                continue
            if frame["kind"] == "offer" and reader.floor is not None and entry.get("seq", 0) <= reader.floor:
                passed_over(frame)
                continue
            reply = entry["body"].get("reply_to")
            if (not isinstance(reply, str) or not re.fullmatch(r"[a-z2-7]{20}", reply)
                    or self.runtime.peers.get(reply, self.key) != self.key):
                continue
            self.address = reply
            if frame["kind"] == "offer":
                self.runtime.save_json(self.checkpoint, {"w": reader.channel.w, "instance": reader.instance, "seq": entry["seq"]})
            return frame
        raise TransferError("Tidsavbrudd i påvente av " + "/".join(kinds) + ". Kontroller begge terminalene.")

    def start_fresh(self):
        """What the channels hold now came before this receive started: an offer among it is passed over, as one a
        sender gave up on may be (the field test of 9 December 2026). The service's count of the thread marks it,
        so no clock is asked."""
        for reader in self.readers:
            status, page = self.runtime.client.read(reader.channel.w, reader.channel.read_key, reader.after, wait=0, limit=1)
            why = self.ended(reader, status, page)
            if why is not None:
                raise ChannelGone(why)
            if status == 200 and isinstance(page, dict) and type(page.get("count")) is int:
                reader.floor = page["count"]

    # Over HTTPS the service carries a file at once: nothing to check before the offer, and no wait longer than asked.
    def before_offer(self, offer):
        return None

    def phase_seconds(self, timeout, size):
        return timeout

    def describe(self, offer):
        return None


def core_too_old():
    """What is said when the aamio loaded has no limits() in its transport service, as 0.7.9 has not: its version and
    the folder it was loaded from. In the field test of 9 December 2026 a checkout and aamio 0.7.9 from pip both called
    themselves 0.7.9, and a send over a transport stopped with AttributeError before the offer."""
    import aamio
    return ("aamio-files trenger aamio 0.7.10 eller nyere for filer over en lokal transport, og aamio %s er lastet fra %s. "
            "Oppgrader med pip install --upgrade aamio, eller legg en nyere først i PYTHONPATH. Ingenting er sendt eller tatt imot."
            % (getattr(aamio, "__version__", "?"), os.path.dirname(os.path.abspath(aamio.__file__))))


class CarriedLink:
    """A partner bound to a transport: every frame goes as a message over it, and never over HTTPS instead.

    What comes over the transport waits in the home. This takes only the partner's sealed frames of this transfer and
    leaves the rest, a chat message too, to aamio read. There is no reply address on a transport: the binding is the
    route both ways.
    """
    def __init__(self, runtime, peer, timeout, max_seconds=MAX_SECONDS):
        self.runtime = runtime
        self.partner = peer["name"]
        self.key = peer["key"]
        self.pk = base64.urlsafe_b64decode(self.key + "=" * (-len(self.key) % 4))
        self.timeout = timeout
        self.max_seconds = max_seconds
        self.service = runtime.transport_service()
        # What a route takes is the core's to say, and only aamio 0.7.10 says it: an older core is named here, before
        # the transport starts and before anything goes.
        if not callable(getattr(self.service, "limits", None)):
            raise TransferError(core_too_old())
        # The transport runs while this process holds the home, so the partner's frames have somewhere to come.
        self.service.start()
        self.stale, self.said = set(), set()

    def start_fresh(self):
        """What waits in the home now came before this receive started: an offer among it is passed over."""
        self.stale = {entry["mark"] for entry in self.service.entries()}

    def limits(self, size):
        return self.service.limits(self.pk, size=size)

    def send(self, frame):
        sent = self.runtime.send(self.key, "aamio-files " + frame["kind"], {"files": frame})
        if sent.get("status") == "unknown":
            raise TransferError(f"{sent.get('via')} fikk ingen kvittering for {frame['kind']}, og partneren kan ha fått det eller ikke. "
                                "Se aamio transport list før nytt forsøk.")

    def wait(self, kinds, seconds, agreement=None):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            for entry in self.service.entries():
                frame = frame_of(entry, self.key, kinds, agreement)
                if frame is None:
                    continue
                if frame["kind"] == "offer" and entry["mark"] in self.stale:
                    if entry["mark"] not in self.said:
                        self.said.add(entry["mark"])
                        passed_over(frame)
                    continue
                self.service.taken([entry["mark"]])
                return frame
            time.sleep(min(0.5, max(0, end - time.monotonic())))
        raise TransferError("Tidsavbrudd i påvente av " + "/".join(kinds) + ". Kontroller begge terminalene.")

    def estimate(self, size):
        """Seconds the transfer of a file of size bytes takes on the medium: the data, and the three small messages."""
        return self.limits(carried_size(size))["seconds"] + 3 * self.limits(SMALL_CONTENT)["seconds"]

    def before_offer(self, offer):
        """Stops before the offer when the medium cannot carry the file in one message, goes readable, or would take
        longer than the owner allows; else says how long it will take."""
        need = carried_size(offer["size"])
        said = self.limits(need)
        route = f"{said['via']} (profilen {said['profile']})"
        if not said["sealed"]:
            raise Refused(f"Ruten til {self.partner} over {route} er lesbar, og filer sendes bare forseglet. "
                          "Bind partneren med en forseglet profil.")
        if need > said["max_content"]:
            most = max(0, 3 * ((said["max_content"] - carried_size(0)) // 4))
            raise Refused(f"Fila er for stor for {route}: {offer['size']} byte, og høyst {most} byte går i én melding der "
                          f"med rammer på {said['frame']} byte. Ingenting er sendt.")
        # The core's estimate is of a medium where nothing is lost. Frames lost on a slow one are sent again, so it is
        # the least the transfer takes, and said so (the field test of 9 December 2026: Zigbee took three times it).
        seconds = self.estimate(offer["size"])
        if seconds > self.max_seconds:
            raise Refused(f"Overføringen tar minst {round(seconds)} s over {route}, og grensen er {self.max_seconds} s. "
                          "Hev den med --max-seconds, eller send en mindre fil. Ingenting er sendt.")
        print(f"Over {said['via']}: minst {round(seconds)} s, mer hvis rammer går tapt.", flush=True)

    def phase_seconds(self, timeout, size):
        """The wait for the file and its receipt: as long as asked, and at least three times the least the medium needs."""
        return max(timeout, math.ceil(3 * self.limits(carried_size(size))["seconds"]))

    def describe(self, offer):
        return f"Via: {self.service.limits(self.pk)['via']}, minst {round(self.estimate(offer['size']))} s"


def response(kind, agreement):
    return {"v": 1, "kind": kind, "id": agreement["id"], "sha256": agreement["sha256"]}


def send_file(link, addon, path, timeout, log=NO_LOG):
    path = path.resolve(strict=True)
    offer = addon.call("offer", path)
    link.before_offer(offer)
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
        result = link.wait(("saved", "failed"), link.phase_seconds(timeout, offer["size"]), offer)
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
    link.start_fresh()
    print(f"Venter på filtilbud fra {link.partner} ...", flush=True)
    offer = addon.call("inspect", compact(link.wait(("offer",), timeout)))
    log.event("offer_received", offer)
    via = link.describe(offer)
    print(f"Avsender: {link.partner} ({link.key})\nOverføring: {offer['id']}\n"
          f"Fil: {offer['name']} ({offer['size']} byte)\n" + (via + "\n" if isinstance(via, str) else "") +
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
    packet = link.wait(("data", "cancel"), link.phase_seconds(timeout, offer["size"]), offer)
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
    send.add_argument("--max-seconds", type=int, default=MAX_SECONDS,
                      help="over en lokal transport: stopp før tilbudet når overføringen ville tatt lenger (standard 600)")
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
    if args.mode == "send" and args.max_seconds < 1:
        parser.error("--max-seconds er et helt antall sekunder, minst 1")
    home = args.home.expanduser().resolve()
    if not (home / "key").is_file():
        parser.error("Velg et eksisterende AAMIO-hjem. Kjør aamio init før første bruk.")
    # Where the core runs it: enabled in the home, or named in AAMIO_ADDONS as a checkout is (the field test of 9 December).
    if not any(getattr(module, "NAME", None) == "files" for module in addons.loaded(str(home))):
        parser.error("Aktiver først tillegget i dette hjemmet med aamio addon enable files.")
    runtime = Runtime(home=str(home))
    try:
        addon = Addon(home)
        peer = runtime.partner_by_key(args.partner) or runtime.partner_by_name(args.partner)
        if not peer:
            raise TransferError("Ukjent partner. Registrer den bekreftede offentlige nøkkelen med aamio partner add.")
        if runtime._bound_partner(peer["key"]) is not None:
            # A partner bound to a transport is reached over it, as aamio send reaches it, and never over HTTPS.
            if args.channel != "inbox" or getattr(args, "open_channel", False) or getattr(args, "reply_to", None):
                raise Refused(f"{peer['name']} er bundet til en lokal transport, og --channel, --open-channel og --reply-to "
                              "gjelder bare innbokser over HTTPS. Ingenting er sendt.")
            link = CarriedLink(runtime, peer, args.timeout, getattr(args, "max_seconds", MAX_SECONDS))
            where = "transport"
        else:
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
            where = channel.label
        log = TransferLog(args.log, args.mode, link.partner, link.key)
        log.event("start", channel=where)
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
    except Refused as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (TransferError, ValueError, LookupError, OSError, RuntimeError, subprocess.TimeoutExpired, ImportError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Avbrutt.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

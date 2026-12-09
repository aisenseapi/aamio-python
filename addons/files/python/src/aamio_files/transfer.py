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


class TransferError(Exception):
    pass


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
        self.channel = channel
        self.timeout = timeout
        self.pending = deque()
        self.after = channel.after
        self.instance = channel.instance
        # A file reader has its own cursor. Chat and other add-ons keep theirs.
        slot = hashlib.sha256((self.key + "\n" + channel.label).encode()).hexdigest()
        self.checkpoint = "files-received-" + slot + ".json"
        path = Path(runtime.home_file(self.checkpoint))
        if path.is_file():
            saved = json.loads(path.read_text(encoding="utf-8-sig"))
            if saved["w"] == channel.w and (self.instance is None or saved["instance"] == self.instance):
                self.instance = saved["instance"]
                self.after = max(self.after, saved["seq"])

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
        wait = min(3, max(0, int(end - time.monotonic())))
        status, page = self.runtime.client.read(self.channel.w, self.channel.read_key,
                                               self.after, wait=wait, limit=32)
        if status == 429:
            return "limit"
        if status != 200 or not isinstance(page, dict) or not isinstance(page.get("messages"), list):
            raise TransferError(f"Kunne ikke lese filkanalen (HTTP {status}).")
        instance = page.get("instance")
        if (page.get("exists") is False or page.get("reset") or
                self.instance and instance != self.instance or
                self.channel.created_at and page.get("created_at") != self.channel.created_at):
            raise TransferError("Filkanalen er utløpt eller erstattet. Opprett kontakt på nytt.")
        self.instance = instance
        for raw in page["messages"]:
            if not isinstance(raw, dict):
                continue
            seq = raw.get("seq")
            if type(seq) is not int or seq <= self.after:
                continue
            self.after = seq
            if raw.get("from") == self.key and raw.get("verified") is True:
                self.pending.append(self.runtime._read_entry(self.channel, raw))
        return "messages" if page["messages"] else "empty"

    def wait(self, kinds, seconds, agreement=None):
        end = time.monotonic() + seconds
        backoff = 0.5
        while time.monotonic() < end:
            if not self.pending:
                if "offer" in kinds and self.channel.label == "inbox":
                    # The runtime handles the refresh interval and backs off on refusal.
                    self.runtime.publish_presence()
                outcome = self.read_batch(end)
                if outcome != "messages":
                    delay = backoff if outcome == "limit" else 0.25
                    time.sleep(min(delay, max(0, end - time.monotonic())))
                backoff = min(8, backoff * 2) if outcome == "limit" else 0.5
                continue
            entry = self.pending.popleft()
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
                self.runtime.save_json(self.checkpoint, {"w": self.channel.w, "instance": self.instance, "seq": entry["seq"]})
            return frame
        raise TransferError("Tidsavbrudd i påvente av " + "/".join(kinds) + ". Kontroller begge terminalene.")


def response(kind, agreement):
    return {"v": 1, "kind": kind, "id": agreement["id"], "sha256": agreement["sha256"]}


def send_file(link, addon, path, timeout):
    path = path.resolve(strict=True)
    offer = addon.call("offer", path)
    try:
        link.send(offer)
    except LookupError as error:
        raise TransferError(f"Fant ingen bekreftet rute til {link.partner}. Tilbudet ble ikke sendt. {error}") from error
    print(f"Tilbud sendt til {link.partner}: {offer['name']} ({offer['size']} byte).", flush=True)
    decision = link.wait(("accept", "decline"), timeout, offer)
    if decision["kind"] == "decline":
        print("Mottakeren avslo. Ingen filinnhold sendt.")
        return False
    try:
        packet = addon.call("pack", path, compact(offer))
    except (TransferError, OSError):
        link.send(response("cancel", offer))
        raise
    link.send(packet)
    try:
        result = link.wait(("saved", "failed"), timeout, offer)
    except (TransferError, OSError, RuntimeError) as e:
        raise TransferError(f"Filinnholdet ble sendt. Lagring er ubekreftet. {e}") from e
    if result["kind"] == "failed":
        raise TransferError("Mottakeren klarte ikke å lagre og kontrollere filen.")
    print(f"Mottatt av {link.partner}: {offer['name']}  SHA-256 {offer['sha256']}")
    return True


def receive_file(link, addon, directory, timeout, confirm=input):
    directory = directory.resolve(strict=True)
    if not directory.is_dir():
        raise TransferError("Velg en eksisterende mottaksmappe.")
    print(f"Venter på filtilbud fra {link.partner} ...", flush=True)
    offer = addon.call("inspect", compact(link.wait(("offer",), timeout)))
    print(f"Avsender: {link.partner} ({link.key})\nOverføring: {offer['id']}\n"
          f"Fil: {offer['name']} ({offer['size']} byte)\n"
          f"SHA-256: {offer['sha256']}\nMål: {directory / offer['name']}", flush=True)
    try:
        approved = confirm("Lagre filen? Skriv ja for å godta: ").strip().casefold() == "ja"
    except EOFError:
        approved = False
    if not approved:
        link.send(response("decline", offer))
        print("Avslått.")
        return False
    link.send(response("accept", offer))
    packet = link.wait(("data", "cancel"), timeout, offer)
    if packet["kind"] == "cancel":
        raise TransferError("Avsenderen avbrøt før filinnholdet ble sendt.")
    try:
        with tempfile.TemporaryDirectory(prefix="aamio-files-") as folder:
            local_packet = Path(folder, "packet.json")
            local_packet.write_text(compact(packet), encoding="utf-8")
            stored = addon.call("save", compact(offer), local_packet, directory)
    except (TransferError, OSError):
        link.send(response("failed", offer))
        raise
    print("Lagret og kontrollert:", stored["path"], flush=True)
    link.send(stored["receipt"])
    return True


def run():
    from aamio import addons
    from aamio.runtime import Runtime, home_dir
    parser = argparse.ArgumentParser(prog="aamio-files", description="Send én liten fil eller godkjenn ett filtilbud fra en bekreftet AAMIO-partner.")
    parser.add_argument("--home", type=Path, default=Path(home_dir()))
    parser.add_argument("--channel", default="inbox", help="egen mottakskanal, for eksempel kanalen fra en poke")
    parser.add_argument("--timeout", type=int, default=180, help="sekunder per ventefase (standard 180)")
    modes = parser.add_subparsers(dest="mode", required=True)
    send = modes.add_parser("send", help="tilby en fil til en partner")
    send.add_argument("partner")
    send.add_argument("file", type=Path)
    send.add_argument("--reply-to", help="partnerens kjente skriveadresse fra et bekreftet poke-svar")
    receive = modes.add_parser("receive", help="vent på tilbud og bekreft på terminalen")
    receive.add_argument("partner")
    receive.add_argument("directory", type=Path)
    args = parser.parse_args()
    if args.timeout < 1 or args.timeout > 3600:
        parser.error("--timeout må være mellom 1 og 3600 sekunder")
    home = args.home.expanduser().resolve()
    if not (home / "key").is_file():
        parser.error("Velg et eksisterende AAMIO-hjem. Kjør aamio init før første bruk.")
    if "aamio-files" not in [n.lower().replace("_", "-") for n in addons.enabled(str(home))]:
        parser.error("Aktiver først tillegget i dette hjemmet med aamio addon enable files.")
    runtime = Runtime(home=str(home))
    try:
        addon = Addon(home)
        if args.channel == "inbox":
            channel = runtime.ensure_inbox()
            runtime.publish_presence(force=True)
        else:
            channel = runtime.channels.get(args.channel)
            if channel is None or channel.gone or channel.muted or channel.expire_at <= time.time():
                raise TransferError("Den valgte kanalen er ukjent, utløpt eller inaktiv.")
        link = Link(runtime, args.partner, channel, args.timeout, getattr(args, "reply_to", None))
        if args.mode == "send":
            ok = send_file(link, addon, args.file, args.timeout)
        else:
            ok = receive_file(link, addon, args.directory, args.timeout)
        return 0 if ok else 2
    finally:
        runtime.release()


def main():
    try:
        return run()
    except (TransferError, ValueError, LookupError, OSError, RuntimeError, subprocess.TimeoutExpired, ImportError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Avbrutt.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

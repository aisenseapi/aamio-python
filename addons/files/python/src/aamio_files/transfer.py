"""Terminal host for one file transfer. Only format 3 stores encrypted bytes outside AAMIO."""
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

from . import accept_rules, files, storage
from .translog import TransferLog

ADDRESS = re.compile(r"[a-z2-7]{20}")
NO_LOG = TransferLog(None)
# Over a transport: the most content counted for each of the small messages (offer, accept, saved) where a wait is
# worked out, the least where the time their frames take is, and the most seconds those frames may take there unless
# the owner gives more with --max-seconds.
SMALL_CONTENT = 512
SMALL_LEAST = 200
MAX_SECONDS = 600
# Why a frame is over before its receipt, as the core's ended says it when a receipt of the partner's aamio ended it
# (contract 3, A7.1). not_stored: its session had run out there, or was opened before that aamio started again, and it
# was not stored. The other two: that aamio does not know the session, so the frame may have come before it was lost.
# Either way the core sends it no more, and a frame of a transfer may come twice: the other side takes each kind once.
ENDED = ("not_stored", "session_unknown", "session_unknown_other")
# What the core here turned away of the partner's, where it cost a message, as the terminal says it.
TURNED_AWAY = {
    "carry_session_expired": "samtalen den kom i, var utløpt her: den ble åpnet før dette programmet startet, eller har levd lenger enn profilen gir",
    "carry_session_unknown": "aamio her kjenner ikke samtalen den kom i",
    "carry_too_large": "den var større enn profilen for partneren tar",
    "carry_rate_limited": "partneren har sendt mer på ett minutt enn aamio tar imot",
}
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
# The refusals of an offer that are about the file chosen: larger than the add-on takes or no regular file, or a name
# it does not carry. The send stops before anything is sent, as it does at the medium's limits, and with their code: a
# file one byte over ended with 1, the code an unclear delivery has (the field round of 10 December 2026).
NOT_OFFERED = ("file_limit", "invalid_name")
# A file over 16 KiB is checked here and not by the add-on's process, so its refusals are said here too.
REFUSED_LARGE = dict(REFUSED, file_limit="Velg en vanlig fil på høyst 16 MiB (16777216 byte).")


def said(error):
    """What stopped a transfer, as the terminal says it."""
    return REFUSED_LARGE.get(error.reason, str(error)) if isinstance(error, files.Invalid) else str(error)


class TransferError(Exception):
    pass


class TimedOut(TransferError):
    """Nothing the partner sent came within the wait."""


class ChannelGone(TransferError):
    """The channel read here has ended at the service: expired, swept, or replaced by another thread. Exit code 3."""


class Refused(TransferError):
    """Stopped before anything was sent, as the medium, the owner's limit or the add-on's own limits on a file say.
    Exit code 2."""


class Unconfirmed(TransferError):
    """The file is saved and checked here, and the sender has no receipt for the word that says so. Exit code 4."""


def spoken(seconds):
    """The time frames take on a medium, as the terminal says it: whole seconds they have used for certain, so never
    more than they take, and never at least 0 s."""
    return "under ett sekund" if seconds < 1 else "minst %d s" % int(seconds)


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
    if (not isinstance(frame, dict) or type(frame.get("v")) is not int or frame["v"] not in (1, 3)
            or frame.get("kind") not in kinds):
        return None
    if agreement and (frame["v"] != agreement.get("v", 1) or frame.get("id") != agreement["id"]
                      or frame.get("sha256") != agreement["sha256"]):
        return None
    if frame["v"] == 3 and not agreement and frame["kind"] != "offer":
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
            # Only for the offer: the same answer to a later call comes after the partner has heard of the file.
            kind = Refused if command == "offer" and response.get("reason") in NOT_OFFERED else TransferError
            raise kind(said or response.get("fix") or response.get("error") or "Tillegget avslo kallet.")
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
        self.held_by_others = set()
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
        # Keep only the transfer identity in the sender's archive, never the object key.
        kwargs = {}
        if frame.get("v") == 3 and frame["kind"] == "data":
            kwargs["archived_data"] = {"files": response("data", frame)}
        sent = self.runtime._send(self.address, self.key, None, "aamio-files " + frame["kind"],
                                  {"files": frame}, reply_to=self.channel.w, **kwargs)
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
            if not isinstance(reply, str) or not re.fullmatch(r"[a-z2-7]{20}", reply):
                continue
            if self.runtime.peers.get(reply, self.key) != self.key:
                # The signature proves who names the address, not who holds it: an address another key is bound to
                # is not answered and not rebound, as in a read. Said once for the address, since the receiver
                # otherwise waits on without a word.
                if reply not in self.held_by_others:
                    self.held_by_others.add(reply)
                    print(f"Hoppet over en melding fra {self.partner}: den oppgir svaradressen {reply}, som dette "
                          "hjemmet har bundet til en annen nøkkel. Ingenting er sendt dit. Partneren kan sende fra en "
                          "annen kanal.", file=sys.stderr, flush=True)
                continue
            self.address = reply
            if self.runtime.peers.get(reply) is None:
                # The address a verified frame of the partner's names is the partner's from now on, written down as a
                # read binds it, so a send --reply-to to it after this receive is taken (finding 19 of the field round
                # of 10 December 2026). An address another key holds is passed over above and never rebound.
                self.runtime._bind_settled(reply, self.key)
                try:
                    self.runtime.save_state()
                except OSError as error:
                    # Writing it down serves the next command, not this transfer: a home that cannot be written to
                    # took the file before the binding was kept, and takes it still (the release check of
                    # 11 December 2026). Said once, since the address is bound in this process from here on.
                    print(f"Svaradressen fra {self.partner} er ikke skrevet ned i dette hjemmet ({error}). Overføringen "
                          "fortsetter. Før en send --reply-to til den adressen binder aamio read den.",
                          file=sys.stderr, flush=True)
            if frame["kind"] == "offer":
                self.runtime.save_json(self.checkpoint, {"w": reader.channel.w, "instance": reader.instance, "seq": entry["seq"]})
            return frame
        raise TimedOut("Tidsavbrudd i påvente av " + "/".join(kinds) + ". Kontroller begge terminalene.")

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

    def reply_address(self):
        """The address this side's frames go to. In a receive that is the one the partner's verified offer named, and
        None until the offer has come. receive says it with the offer, since send --reply-to takes it: in the short
        field round of 11 December 2026 the address was bound and never shown, and was read out of the home's archive
        of sent messages."""
        return self.address

    # And the service has a message when send returns: no receipt to wait for before the program leaves.
    def answer_seconds(self, timeout):
        return timeout

    def settle(self, kinds, seconds):
        return []


def core_too_old():
    """What is said when the aamio loaded has no limits() in its transport service, as 0.7.9 has not: its version and
    the folder it was loaded from. In the field test of 9 December 2026 a checkout and aamio 0.7.9 from pip both called
    themselves 0.7.9, and a send over a transport stopped with AttributeError before the offer."""
    import aamio
    return ("Denne versjonen krever aamio 0.7.16 eller nyere. Her er aamio %s lastet fra %s. "
            "Oppgrader aamio i det aktive miljøet. For frakoblet bruk, installer kontrollerte hjul med --no-index. Sjekk også PYTHONPATH. Ingenting er sendt eller tatt imot."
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
        self.single_attempt = False
        self.service = runtime.transport_service()
        # Check the required transport methods before starting a transfer.
        if not all(callable(getattr(self.service, name, None)) for name in ("limits", "outcome", "refused", "drain")):
            raise TransferError(core_too_old())
        # The transport runs while this process holds the home, so the partner's frames have somewhere to come.
        self.service.start()
        self.stale, self.said = set(), set()
        # What this transfer sent that has no receipt yet, by the core's mark; the frames sent a second time, each
        # once; and what the core turned away of the partner's, said once.
        self.sent, self.again, self.turned = {}, set(), set()

    def start_fresh(self):
        """What waits in the home now came before this receive started: an offer among it is passed over."""
        self.stale = {entry["mark"] for entry in self.service.entries()}

    def limits(self, size):
        return self.service.limits(self.pk, size=size)

    def send(self, frame):
        options = {}
        if getattr(self, "single_attempt", False):
            # The core includes the last whole UTC second. Round down, never up.
            options["local_send_until"] = int(time.time() + self.timeout) - 1
        sent = self.runtime.send(self.key, "aamio-files " + frame["kind"], {"files": frame}, **options)
        if sent.get("status") == "unknown":
            if sent.get("ended") in ENDED:
                return self.send_again(frame, sent["ended"])
            raise TransferError(f"{sent.get('via')} fikk ingen kvittering for {frame['kind']}, og partneren kan ha fått det eller ikke. "
                                "Se aamio transport list før nytt forsøk.")
        if sent.get("status") != "confirmed" and sent.get("mark"):
            # The core goes on sending it while this program runs: what becomes of it is looked at in watch.
            self.sent[sent["mark"]] = frame

    def send_again(self, frame, ended):
        """A frame the partner's aamio answered that it did not store, since the session it went in had run out there or
        was opened before that aamio started again, or one whose session that aamio does not know (the field round of
        10 December 2026): it goes once more, and the core takes a new session for it. A second such answer for the
        same frame ends the transfer."""
        if getattr(self, "single_attempt", False):
            raise TransferError("Single attempt ended without confirmation. Query status before resuming.")
        what = (frame["kind"], frame.get("id", frame.get("token")))
        if what in self.again:
            raise TransferError(f"{self.partner}s aamio tok ikke imot {frame['kind']} i en ny samtale heller. "
                                "Start begge sider på nytt, og prøv igjen.")
        self.again.add(what)
        if ended == "not_stored":
            why = f"{self.partner}s aamio tok ikke imot {frame['kind']}, fordi samtalen den gikk i, var utløpt der."
        else:
            why = f"{self.partner}s aamio kjenner ikke samtalen {frame['kind']} gikk i, og kan ha fått den eller ikke."
        print(why + " Sender på nytt i en ny samtale.", file=sys.stderr, flush=True)
        self.send(frame)

    def watch(self):
        """What has happened meanwhile to what this transfer sent, and to what the partner sent: a frame the partner's
        aamio did not store goes again, one whose tries are used ends the transfer, and a message of the partner's that
        the core here turned away is said, once. Neither was said by either side until the field round of 10 December."""
        for mark, frame in list(self.sent.items()):
            now = self.service.outcome(mark)
            if now.get("status") == "confirmed":
                del self.sent[mark]
            elif now.get("status") == "unknown":
                del self.sent[mark]
                if now.get("ended") in ENDED:
                    self.send_again(frame, now["ended"])
                else:
                    raise TransferError(f"Det kom ingen kvittering for {frame['kind']} fra {self.partner}, og alle forsøkene er brukt. "
                                        "Partneren kan ha fått det eller ikke. Se aamio transport list før nytt forsøk.")
        for refusal in self.service.refused(self.pk):
            what = (refusal.get("session"), refusal.get("code"))
            if what in self.turned or refusal.get("code") not in TURNED_AWAY:
                continue
            self.turned.add(what)
            told = (f"{self.partner}s aamio får beskjed om det." if refusal.get("answered")
                    else f"{self.partner}s aamio får ikke beskjed om det over transporten.")
            print(f"En melding fra {self.partner} ble avvist her: {TURNED_AWAY[refusal['code']]}. {told}",
                  file=sys.stderr, flush=True)

    def wait(self, kinds, seconds, agreement=None):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.watch()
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
                # The partner's next frame shows that what went before it arrived: no receipt is waited for any more.
                self.sent.clear()
                return frame
            time.sleep(min(0.5, max(0, end - time.monotonic())))
        raise TransferError("Tidsavbrudd i påvente av " + "/".join(kinds) + ". Kontroller begge terminalene.")

    def least(self, size):
        """Seconds the frames of the transfer of a file of size bytes take on the medium at the rate the transport gave:
        the data, and the three small messages at the least they are. The waits, the core's own answers and frames
        sent again come on top. The core's wait for a send, with its slack, was said here as the least a transfer
        takes, and over LoRa a file took a quarter to a half of it (the field round of 10 December 2026)."""
        return self.limits(carried_size(size))["least"] + 3 * self.limits(SMALL_LEAST)["least"]

    def before_offer(self, offer):
        """Stops before the offer when the medium cannot carry the file in one message, goes readable, or its frames
        alone would take longer than the owner allows; else says how long they take."""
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
        # The time the frames take is the least a transfer takes, and what the owner's limit is held against: a file
        # whose frames alone take longer cannot arrive within it. Frames lost on a slow medium are sent again, and
        # every message waits for its turn, so a transfer takes longer (9 December 2026: Zigbee took three times it).
        seconds = self.least(offer["size"])
        if seconds > self.max_seconds:
            raise Refused(f"Rammene bruker {spoken(seconds)} over {route}, og grensen er {self.max_seconds} s. "
                          "Hev den med --max-seconds, eller send en mindre fil. Ingenting er sendt.")
        print(f"Over {said['via']}: rammene bruker {spoken(seconds)} på mediet. "
              "Venting og rammer som sendes på nytt, kommer i tillegg.", flush=True)

    def phase_seconds(self, timeout, size):
        """The wait for the file and its receipt: as long as asked, and at least three times what a send of it waits."""
        return max(timeout, math.ceil(3 * self.limits(carried_size(size))["seconds"]))

    def answer_seconds(self, timeout):
        """The wait for the receipt of this side's last message: as long as asked, and at least three times what a send
        of a small message waits on the medium."""
        return max(timeout, math.ceil(3 * self.limits(SMALL_CONTENT)["seconds"]))

    def describe(self, offer):
        return f"Via: {self.service.limits(self.pk)['via']}, {spoken(self.least(offer['size']))} på mediet"

    def reply_address(self):
        """None: there is no reply address on a transport, where the binding is the route both ways."""
        return None

    # A receipt is the partner's core saying it has the message: over a transport the host waits for it and says so.
    confirms = True

    def settle(self, kinds, seconds):
        """Before the program leaves. The frames of kinds this transfer sent are waited for until each has its receipt,
        for seconds at the most: the core sends them again only while this process runs, and a receiver that left with
        its last word unconfirmed left the sender waiting for it (the field round of 10 December 2026). Then what the
        core has queued is let go out, as the receipt it owes for the partner's last message. Gives the kinds that
        have no receipt yet."""
        end = time.monotonic() + seconds
        while True:
            self.watch()
            left = [frame["kind"] for frame in self.sent.values() if frame["kind"] in kinds]
            if not left or time.monotonic() >= end:
                break
            time.sleep(min(0.5, max(0, end - time.monotonic())))
        self.service.drain(max(1.0, min(float(seconds), self.limits(SMALL_CONTENT)["seconds"])))
        return left


def response(kind, agreement):
    return {"v": agreement["v"], "kind": kind, "id": agreement["id"], "sha256": agreement["sha256"]}


# What can stop a send or a wait on a link: the host's own errors, and the core's, which are of these kinds.
STOPPED = (TransferError, OSError, RuntimeError, LookupError, ValueError)


def unconfirmed(link, kinds, timeout):
    """The last wait, after a transfer is decided: the kinds of this side's last word that have no receipt yet and lie
    in the outbox, as settle gives them. What stops the wait, as a transport that went down or a word whose tries ran
    out, is said and changes nothing that was decided before it; nothing waits in the outbox then."""
    try:
        return link.settle(kinds, link.answer_seconds(timeout))
    except STOPPED as error:
        print(str(error), file=sys.stderr, flush=True)
        return []


def storage_notice(store):
    print(f"Ekstern lagring: {store.provider} ({store.host}). "
          "Lagringstjenesten kan se IP-adressen din, størrelsen og tidspunktet.", flush=True)


def send_file(link, addon, path, timeout, log=NO_LOG, *, provider=None, allow_storage=False):
    path = path.resolve(strict=True)
    store = None
    if path.stat().st_size > files.LIMIT and not isinstance(link, CarriedLink):
        provider = storage.selected(provider)
        if provider == "off":
            raise Refused("Fila er større enn 16 KiB, og ekstern lagring er slått av.")
        try:
            store = storage.destination(provider, storage.seconds_for(timeout))
            offer = storage.offer(path, provider)
        except ValueError as exc:
            raise Refused(said(exc)) from exc
        storage_notice(store)
        if not storage.allowed(provider, link.key, allow_storage):
            try:
                approved = sys.stdin.isatty() and input(
                    f"Tilby {offer['name']} til {link.partner} ({link.key}) via {provider}? Skriv ja: "
                ).strip().casefold() == "ja"
            except EOFError:
                approved = False
            if not approved:
                raise Refused("Ekstern lagring er ikke godkjent for denne partneren. Ingenting er sendt.")
    else:
        offer = addon.call("offer", path)
    link.before_offer(offer)
    try:
        link.send(offer)
    except LookupError as error:
        raise TransferError(f"Fant ingen bekreftet rute til {link.partner}. Tilbudet ble ikke sendt. {error}") from error
    log.event("offer_sent", offer)
    print(f"Tilbud sendt til {link.partner}: {offer['name']} ({offer['size']} byte), overføring {offer['id']}.", flush=True)
    try:
        # saved at once: the partner has the file from an offer before this one, whose receipt was lost on the way.
        decision = link.wait(("accept", "decline", "saved") if store else ("accept", "decline"), timeout, offer)
    except TimedOut as error:
        if store is None:
            raise
        # An aamio-files from before format 3 passes the offer over without a word on either side.
        raise TransferError(f"{error} Har {link.partner} en eldre aamio-files, tar den ikke imot filer over 16 KiB.") from error
    if decision["kind"] == "decline":
        log.event("declined_by_peer")
        print("Mottakeren avslo. Ingen filinnhold sendt.")
        # The receipt the core owes for the answer goes out before the transport stops.
        unconfirmed(link, (), timeout)
        return False
    if decision["kind"] == "saved":
        unconfirmed(link, (), timeout)
        print(f"{link.partner} har fila fra før, så den ble ikke lastet opp på nytt.")
        return confirmed(link, offer, log)
    log.event("accepted")
    try:
        packet = storage.pack(path, offer, store) if store else addon.call("pack", path, compact(offer))
    except (TransferError, OSError, ValueError):
        link.send(response("cancel", offer))
        if unconfirmed(link, ("cancel",), timeout):
            print(f"Avbruddet er ikke kvittert av {link.partner}, som kan stå og vente på filinnholdet.", file=sys.stderr, flush=True)
        raise
    if store:
        # The upload took its time, and the partner answers at the address this message names.
        link.keep_inbox()
    link.send(packet)
    log.event("data_sent")
    try:
        result = link.wait(("saved", "failed"), link.phase_seconds(timeout, offer["size"]), offer)
    except (TransferError, OSError, RuntimeError) as e:
        again = (f" Send den samme fila en gang til mens {link.partner} tar imot. Har {link.partner} den alt, kommer "
                 "bekreftelsen uten ny opplasting.") if store else ""
        raise TransferError(f"Filinnholdet ble sendt. Lagring er ubekreftet. {e}{again}") from e
    # The partner's last word has come. The receipt the core owes for it is queued now, and goes out before the
    # transport stops: the partner waits for it before it leaves.
    unconfirmed(link, (), timeout)
    if result["kind"] == "failed":
        log.event("failed_by_peer")
        raise TransferError("Mottakeren klarte ikke å lagre og kontrollere filen.")
    return confirmed(link, offer, log)


def confirmed(link, offer, log):
    log.event("saved_receipt")
    print(f"Mottatt av {link.partner}: {offer['name']}  SHA-256 {offer['sha256']}")
    return True


def receive_file(link, addon, directory, timeout, confirm=input, rules=(), log=NO_LOG, *,
                 provider=None, allow_storage=False):
    directory = directory.resolve(strict=True)
    if not directory.is_dir():
        raise TransferError("Velg en eksisterende mottaksmappe.")
    link.start_fresh()
    print(f"Venter på filtilbud fra {link.partner} ...", flush=True)
    proposed = link.wait(("offer",), timeout)
    external = proposed.get("v") == 3
    offer = storage.inspect(proposed) if external else addon.call("inspect", compact(proposed))
    log.event("offer_received", offer)
    store = stored = None
    if external:
        provider = storage.selected(provider)
        try:
            if isinstance(link, CarriedLink):
                raise Refused("Ekstern lagring brukes ikke for en partner på lokal transport.")
            if provider != offer["provider"]:
                raise Refused(f"{link.partner} tilbyr fila gjennom {offer['provider']}, og her er {provider} valgt. "
                              "Velg det samme i begge ender med --big-files-storage.")
            if not (storage.allowed(provider, link.key, allow_storage) if rules else sys.stdin.isatty()):
                raise Refused("Ekstern lagring er ikke godkjent for denne partneren.")
            store = storage.destination(provider, storage.seconds_for(timeout))
            if provider == "folder" and directory.is_relative_to(store.root):
                raise Refused("Velg en privat mottaksmappe utenfor den delte mappen.")
        except (Refused, ValueError, OSError) as exc:
            link.send(response("decline", offer))
            log.event("declined")
            unconfirmed(link, ("decline",), timeout)
            print(str(exc), file=sys.stderr, flush=True)
            return False
        # The same file offered again, as after a receipt that was lost: it is here, and nothing is fetched.
        stored = storage.already(offer, directory)
    # Another file has the name, and it is never overwritten: no content is asked for, on any medium.
    taken = not stored and files.occupied(offer, directory)
    if external and not stored and not taken:
        storage_notice(store)
    via = link.describe(offer)
    # The address the offer asked for answers at is the one a send --reply-to back to this partner takes.
    reply = link.reply_address()
    print(f"Avsender: {link.partner} ({link.key})\n" + (f"Svaradresse: {reply}\n" if isinstance(reply, str) else "") +
          f"Overføring: {offer['id']}\n"
          f"Fil: {offer['name']} ({offer['size']} byte)\n" + (via + "\n" if isinstance(via, str) else "") +
          f"SHA-256: {offer['sha256']}\nMål: {directory / offer['name']}", flush=True)
    if rules:
        # The owner's own rules answer in place of the question; an offer none of them fits is declined.
        approved, why = accept_rules.decide(rules, offer)
        if not (approved and taken):
            print(("Godtatt: " if approved else "Avslått: ") + why, flush=True)
    if taken and (not rules or approved):
        approved, why = False, "navnet er i bruk i mottaksmappa"
        print(f"Avslått: mottaksmappa har en annen fil med navnet {offer['name']}, og den blir ikke overskrevet. "
              f"Flytt den eller velg en annen mappe, og be {link.partner} sende på nytt.", flush=True)
    elif not rules:
        why = "spørsmålet på terminalen"
        try:
            question = (f"Fila ligger der fra før. Bekrefte det til {link.partner}?" if stored
                        else f"Hente via {provider} og lagre filen?" if external else "Lagre filen?")
            approved = confirm(question + " Skriv ja for å godta: ").strip().casefold() == "ja"
        except EOFError:
            approved = False
    log.event("approved" if approved else "declined", rule=why)
    if not approved:
        link.send(response("decline", offer))
        print("Avslått.")
        if unconfirmed(link, ("decline",), timeout):
            print(f"Avslaget er ikke kvittert av {link.partner}. Det ligger i utboksen og sendes igjen neste gang aamio kjører "
                  f"i dette hjemmet, og når bare fram mens kommandoen hos {link.partner} fortsatt venter.", file=sys.stderr, flush=True)
        return False
    if stored:
        log.event("saved_local", path=stored["path"], already=True)
        print("Fila lå der fra før, og er kontrollert:", stored["path"], flush=True)
    else:
        stored = fetch(link, addon, offer, store, directory, timeout, log)
        log.event("saved_local", path=stored["path"])
        print("Lagret og kontrollert:", stored["path"], flush=True)
    # The sender waits for this word, and the core sends it again only while this program runs: it stays until the
    # receipt for it has come. In the field round of 10 December 2026 the receiver left after one send's wait, with 0.
    # The file is saved from here on, so over a transport whatever stops the word leaves one state, said as such: saved
    # here, and the sender without the word. Over HTTPS the service has the message when send returns, as before.
    try:
        link.send(stored["receipt"])
        log.event("receipt_sent")
        waited = link.answer_seconds(timeout)
        left = link.settle(("saved",), waited)
    except STOPPED as error:
        if getattr(link, "confirms", False) is not True:
            raise
        log.event("receipt_unconfirmed")
        raise Unconfirmed(f"Fila er lagret og kontrollert her, men det er ikke bekreftet at {link.partner} har fått beskjeden om det. "
                          f"{error}") from error
    if left:
        log.event("receipt_unconfirmed")
        raise Unconfirmed(f"Fila er lagret og kontrollert her, men {link.partner} har ikke kvittert for beskjeden om det etter {waited} s. "
                          "Beskjeden ligger i utboksen og sendes igjen neste gang aamio kjører i dette hjemmet, for eksempel med "
                          f"aamio read --wait 25. Den når bare fram mens kommandoen hos {link.partner} fortsatt venter. Har den "
                          f"sluttet, tar ikke aamio hos {link.partner} imot beskjeden, og {link.partner} må få vite på en annen "
                          "måte at fila er lagret.")
    if getattr(link, "confirms", False) is True:
        print(f"{link.partner} har kvittert for beskjeden om at fila er lagret.", flush=True)
    return True


def fetch(link, addon, offer, store, directory, timeout, log):
    """The accepted file asked for, taken and saved in directory. Gives its path and the receipt to send."""
    external = store is not None
    if external:
        # The reference comes to the address this answer names, after an upload that may take its time.
        link.keep_inbox()
    link.send(response("accept", offer))
    packet = link.wait(("data", "cancel"), link.phase_seconds(timeout, offer["size"]), offer)
    if packet["kind"] == "cancel":
        log.event("cancelled_by_peer")
        unconfirmed(link, (), timeout)
        raise TransferError("Avsenderen avbrøt før filinnholdet ble sendt.")
    try:
        if external:
            stored = storage.save(offer, packet, store, directory)
        else:
            with tempfile.TemporaryDirectory(prefix="aamio-files-") as folder:
                local_packet = Path(folder, "packet.json")
                local_packet.write_text(compact(packet), encoding="utf-8")
                stored = addon.call("save", compact(offer), local_packet, directory)
    except (TransferError, OSError, ValueError):
        link.send(response("failed", offer))
        if unconfirmed(link, ("failed",), timeout):
            print(f"Beskjeden om at lagringen feilet, er ikke kvittert av {link.partner}, som kan stå og vente.",
                  file=sys.stderr, flush=True)
        raise
    return stored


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
    from aamio.cli import _given_back, _marked
    from aamio.runtime import Runtime, home_dir
    from .v2 import cli as v2
    parser = argparse.ArgumentParser(prog="aamio-files", description=(
        "Send eller motta en fil. Standard er v1 (16 KiB). Velg --v2 på begge sider for gjenopptak "
        "på en forseglet transport (opptil 1 MiB). Over innboksen kan større filer på opptil 16 MiB "
        "bruke kryptert ekstern lagring med samtykke fra begge parter."))
    parser.add_argument("--home", type=Path, default=Path(home_dir()))
    parser.add_argument("--channel", default="inbox", help="egen mottakskanal, for eksempel kanalen fra en poke")
    parser.add_argument("--timeout", type=int, default=180, help="sekunder per ventefase (standard 180)")
    parser.add_argument("--log", type=Path, metavar="FIL",
                        help="skriv én JSON-linje per hendelse i overføringen til denne fila; uten valget skrives ingen logg")
    modes = parser.add_subparsers(dest="mode", required=True)
    send = modes.add_parser("send", allow_abbrev=False, help="tilby en fil til en partner")
    send.add_argument("partner")
    send.add_argument("file", type=Path)
    send.add_argument("--reply-to", help="partnerens kjente skriveadresse: fra et bekreftet poke-svar, eller den receive "
                                         "viser som Svaradresse når partneren har sendt et tilbud")
    send.add_argument("--max-seconds", type=int, default=MAX_SECONDS,
                      help="over en lokal transport: stopp før tilbudet når rammene alene ville brukt lenger på mediet (standard 600)")
    receive = modes.add_parser("receive", allow_abbrev=False, help="vent på tilbud og bekreft på terminalen med v1, eller bruk --v2 og --allow")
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
    for command in (send, receive):
        command.add_argument("--big-files-storage", choices=(*storage.PROVIDERS, "off"),
                             help="lager for filer over 16 KiB (AAMIO_BIG_FILES_STORAGE, standard aisense)")
        command.add_argument("--allow-storage", action="store_true",
                             help="godkjenn valgt lager for denne partneren én gang. Tjenesten ser IP-adressen din")
    v2.arguments(modes, send, receive)
    # A 43-character public key may start with '-'. Use the pinned core's escape
    # for argparse, then restore every field (including a key-shaped filename).
    args = parser.parse_args(_marked(sys.argv[1:]))
    for field, value in vars(args).items():
        if isinstance(value, Path):
            value = Path(_given_back(str(value)))
        setattr(args, field, _given_back(value))
    if args.timeout < 1 or args.timeout > 3600:
        parser.error("--timeout må være mellom 1 og 3600 sekunder")
    if v2.selected(args, parser):
        if getattr(args, "big_files_storage", None) or getattr(args, "allow_storage", False):
            parser.error("--v2 bruker ikke ekstern lagring. Fjern lagringsvalgene.")
        return v2.execute(args)
    try:
        provider = storage.selected(args.big_files_storage)
    except ValueError as error:
        parser.error(str(error))
    rules = []
    if args.mode == "receive":
        try:
            allow_large = provider != "off" and (args.allow_storage or os.environ.get("AAMIO_STORAGE_PARTNER_KEY"))
            rules = accept_rules.parse_rules(args.accept_if, storage.LIMIT if allow_large else files.LIMIT)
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
                ok = send_file(link, addon, args.file, args.timeout, log=log,
                               provider=provider, allow_storage=args.allow_storage)
            else:
                ok = receive_file(link, addon, args.directory, args.timeout, rules=rules, log=log,
                                  provider=provider, allow_storage=args.allow_storage)
        except BaseException as error:
            log.event("error", error=error.__class__.__name__, detail=said(error)[:300])
            raise
        log.event("end", ok=bool(ok))
        return 0 if ok else 2
    finally:
        runtime.release()


def main():
    # The words are Norwegian. Written in the locale's code page they come out garbled on a pipe on Windows, where the
    # console and the Node and PHP editions give UTF-8, so this program writes UTF-8 wherever its output goes.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except (ValueError, OSError):
                pass
    try:
        return run()
    except ChannelGone as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except Refused as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except Unconfirmed as exc:
        print(str(exc), file=sys.stderr)
        return 4
    except (TransferError, ValueError, LookupError, OSError, RuntimeError, subprocess.TimeoutExpired, ImportError) as exc:
        print(said(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Avbrutt.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

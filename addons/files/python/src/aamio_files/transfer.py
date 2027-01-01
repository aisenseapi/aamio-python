"""Terminal host for one file transfer. Only format 3 stores encrypted bytes outside AAMIO."""
import argparse
import base64
from collections import deque
from contextlib import contextmanager, nullcontext
import hashlib
import inspect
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
    "carry_session_expired": "the session it came in had ended here: it was opened before this program started, or has lived longer than the profile allows",
    "carry_session_unknown": "aamio here does not know the session it came in",
    "carry_too_large": "it was larger than the partner's profile allows",
    "carry_rate_limited": "the partner has sent more in one minute than aamio takes",
}
# The refusals of an offer that are about the file chosen: larger than the add-on takes or no regular file, or a name
# it does not carry. The send stops before anything is sent, as it does at the medium's limits, and with their code: a
# file one byte over ended with 1, the code an unclear delivery has (the field round of 10 December 2026).
NOT_OFFERED = ("file_limit", "invalid_name")
# The ready handshake of an inbox transfer. The sender asks within READY_WINDOW seconds, and again after each of
# READY_GAPS: after 1, 3 and 5 seconds, so a partner that starts a moment later is heard at once, and then every fifth
# second, the last time 25 s after the first. The receiver answers one request at most READY_ANSWERS times, which is
# as often as one sender asks, and at most READY_TOTAL times in one receive, declines at most READY_DECLINES offers
# nobody asked it to be ready for, and having answered waits at least READY_GRACE seconds more for the offer: a
# sender that heard the answer does not offer to a receiver that left.
READY_WINDOW = 30
READY_GAPS = (1, 2, 2, 5, 5, 5, 5)
READY_ANSWERS = 8
READY_TOTAL = 24
READY_DECLINES = 3
READY_GRACE = 10
# The service has at most READY_ASK seconds for one request of the handshake: the lookup of the partner, the question,
# the answer, what a read takes beyond its own wait, and the renewal of the own inbox and presence. The core gives a
# request a minute, which is longer than the whole handshake, so one request that never came through held the sender
# until its window was over, with the other questions unasked. A question that got no answer is asked again: it is the
# one frame of a transfer that may be.
READY_ASK = 5


class TransferError(Exception):
    pass


class TimedOut(TransferError):
    """Nothing the partner sent came within the wait."""


class ChannelGone(TransferError):
    """The channel read here has ended at the service: expired, swept, or replaced by another thread. Exit code 3."""


class Refused(TransferError):
    """Stopped before anything was sent, as the medium, the owner's limit or the add-on's own limits on a file say.
    Exit code 2."""


class NotReady(Refused):
    """The partner gave no ready signal within the wait: no offer was sent and nothing was uploaded, so the same send
    can be tried again. Exit code 2."""


class Unconfirmed(TransferError):
    """The file is saved and checked here, and the sender has no receipt for the word that says so. Exit code 4."""


def spoken(seconds):
    """The time frames take on a medium, as the terminal says it: whole seconds they have used for certain, so never
    more than they take, and never at least 0 s."""
    return "less than one second" if seconds < 1 else "at least %d s" % int(seconds)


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
    if frame["kind"] in ("ready_request", "ready"):
        if (not isinstance(frame.get("id"), str) or not re.fullmatch("[0-9a-f]{32}", frame["id"])
                or not isinstance(frame.get("sha256"), str) or not re.fullmatch("[0-9a-f]{64}", frame["sha256"])
                or (frame["kind"] == "ready") != bool(agreement)):
            return None
    elif frame["v"] == 3 and not agreement and frame["kind"] != "offer":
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
    print(f"Skipped an offer that came before this receive started: transfer {frame.get('id')}. "
          "The sender can send it again.", flush=True)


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
            raise TransferError(child.stderr.strip() or "The add-on gave no JSON. Is files enabled?") from None
        if child.returncode:
            # In the add-on's own words, as an agent gets them over MCP.
            # Only for the offer: the same answer to a later call comes after the partner has heard of the file.
            kind = Refused if command == "offer" and response.get("reason") in NOT_OFFERED else TransferError
            raise kind(response.get("fix") or response.get("error") or "The add-on refused the call.")
        return response


class Link:
    def __init__(self, runtime, partner, channel, timeout, address=None):
        peer = runtime.partner_by_key(partner) or runtime.partner_by_name(partner)
        if not peer:
            raise TransferError("Unknown partner. Register the confirmed public key with aamio partner add.")
        self.runtime = runtime
        self.partner = peer["name"]
        self.key = peer["key"]
        if runtime._bound_partner(self.key):
            raise TransferError("The partner uses a local transport. This version supports AAMIO inboxes over HTTP(S).")
        if address and runtime.peers.get(address) != self.key:
            raise TransferError("The reply address is not confirmed for this partner. Read the signed answer to the poke first.")
        self.address = address
        self.fixed_address = address
        self.ready_only = False
        self.asking = False
        self.timeout = timeout
        self.pending = deque()
        self.held_by_others = set()
        self.silent = False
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
        reader = Reader(current, current.after, current.instance)
        # Opened by this runtime while this transfer was already waiting, so what is in it came after the start. Without
        # a floor no ready frame counted there, and a receive whose inbox was renewed answered nobody for the rest of
        # its wait (the review of 1 January 2027).
        reader.floor = current.after
        self.readers.append(reader)
        self.runtime.publish_presence(force=True)
        print(f"The inbox is renewed, with the new address {current.w}. The old one is read until it expires.",
              file=sys.stderr, flush=True)

    @staticmethod
    def ended(reader, status, page):
        """What to tell the owner when the service says the channel has ended, or None while it holds."""
        channel = reader.channel
        if status == 410:
            why = "has expired"
        elif status == 200 and isinstance(page, dict) and (
                page.get("exists") is False or page.get("reset")
                or reader.instance and page.get("instance") != reader.instance
                or channel.created_at and page.get("created_at") != channel.created_at):
            why = "is no longer at the service, or has been replaced by another thread"
        else:
            return None
        if channel.label == "inbox":
            return f"The inbox ({channel.w}) {why}. Start again to get a new inbox."
        return (f"The channel {channel.label} ({channel.w}) {why}. Open a new one with receive --open-channel, "
                "and give the partner the new address.")

    @contextmanager
    def briefly(self, seconds):
        """Gives the service at most this long for each request made inside, and the core's own time back afterwards."""
        client = self.runtime.client
        before = getattr(client, "timeout", None)
        if type(before) not in (int, float) or before <= seconds:
            yield
            return
        client.timeout = max(1, seconds)
        try:
            yield
        finally:
            client.timeout = before

    def drop(self, error):
        """Whether a frame of the handshake got no answer from the service, which is the core's SendFailed with the
        outcome unknown: it may have arrived or not. The copy the core keeps to send again is dropped then, since the
        handshake asks or answers anew and nothing of it is to go out after the transfer is over."""
        if getattr(error, "outcome", None) != "unknown" or getattr(error, "message_id", None) is None:
            return False
        try:
            self.runtime.outbox_forget(error.message_id)
        except Exception:
            pass
        return True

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
            end = min(time.monotonic() + self.timeout, getattr(self, "_ready_deadline", math.inf))
            while time.monotonic() < end:
                status = self.runtime.outbox[sent["message_id"]]["status"]
                if status == "delivered":
                    return
                if status not in {"working", "sending"}:
                    break
                time.sleep(0.25)
            raise TransferError(f"AAMIO has not confirmed {frame['kind']}. Check aamio outbox before you try again.")

    def ask(self, reader, wait, limit):
        """One read of a channel, or None when it says nothing about the channel and is to be asked again: a rate limit,
        a connection that broke, a service or a proxy on its way up. Until 0.5.1 one such answer ended a transfer that
        had minutes left to wait. Said once for each stretch without an answer."""
        if getattr(self, "asking", False):
            # In the handshake a read that gets no answer is given up READY_ASK seconds after its own wait, and made
            # again. The core takes a time for one read from 0.7.22. Before that a read has the core's shortest time.
            most = wait + READY_ASK
            read = self.runtime.client.read
            own = {"timeout": most} if "timeout" in inspect.signature(read).parameters else {}
            with self.briefly(most):
                status, page = read(reader.channel.w, reader.channel.read_key, reader.after, wait=wait, limit=limit, **own)
        else:
            status, page = self.runtime.client.read(reader.channel.w, reader.channel.read_key, reader.after, wait=wait, limit=limit)
        if status == 429:
            return None
        if status == 0 or status >= 500:
            if not self.silent:
                print(f"No answer from aamio ({f'HTTP {status}' if status else 'no connection'}). Trying again.",
                      file=sys.stderr, flush=True)
            self.silent = True
            return None
        self.silent = False
        return status, page

    def read_batch(self, end):
        outcome = "empty"
        for reader in list(self.readers):
            newest = reader is self.readers[-1]
            # Only the newest channel is waited on; an older one is looked at in passing.
            wait = min(3, max(0, int(end - time.monotonic()))) if newest else 0
            answer = self.ask(reader, wait, 32)
            if answer is None:
                return "again"
            status, page = answer
            why = self.ended(reader, status, page)
            if why is not None:
                if not newest:
                    # A renewed inbox's old address has run out: nothing more can come there.
                    self.readers.remove(reader)
                    continue
                raise ChannelGone(why)
            if status != 200 or not isinstance(page, dict) or not isinstance(page.get("messages"), list):
                raise TransferError(f"Could not read the file channel (HTTP {status}).")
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

    def enable_ready(self):
        self.ready_only = True

    def await_ready(self, offer, seconds):
        """Retry the small request only. An ambiguous offer or upload is never retried."""
        window = min(READY_WINDOW, seconds)
        end = time.monotonic() + window
        self._ready_deadline = end
        self.asking = True
        try:
            try:
                self.start_fresh()
            except TimedOut as error:
                # The service gave no answer, so nobody was asked: no ready signal, and nothing sent.
                raise NotReady(f"{error} No file offer was sent and nothing was uploaded.") from error
            request = response("ready_request", offer)
            for gap in (*READY_GAPS, READY_WINDOW):
                now = time.monotonic()
                if now >= end:
                    break
                until = min(now + gap, end)
                # Another machine can have started with no inbox or renewed it.
                self.address = self.fixed_address
                try:
                    with self.briefly(READY_ASK):
                        self.send(request)
                except LookupError as exc:
                    if getattr(exc, "error_code", None) != "partner_offline":
                        raise
                    time.sleep(max(0, until - time.monotonic()))
                    continue
                except RuntimeError as failed:
                    # No answer to the question. It may have arrived all the same, so its answer is waited for as
                    # after any other question.
                    if not self.drop(failed):
                        raise
                try:
                    # The inbox is looked at after every question, also one that took longer than to the next.
                    now = time.monotonic()
                    self.wait(("ready",), min(max(0.5, until - now), max(0, end - now)), offer)
                except TimedOut:
                    continue
                if time.monotonic() < end:
                    return
                break
        finally:
            self.asking = False
            del self._ready_deadline
        raise NotReady(f"No ready signal from {self.partner} within {int(window)} s. No file offer was sent and nothing was "
                       f"uploaded. {self.partner} must be receiving with --ready, with aamio-files 0.6 or later.")

    def decline_unasked(self, frame, reply):
        """A fresh, valid offer this receive was never asked to be ready for: the partner sends without --ready, or
        with an aamio-files from before 0.6. It is answered, so that sender stops at once instead of waiting out its
        time, and the owner here is told why nothing came (the review of 1 January 2027)."""
        print(f"Declined an offer from {self.partner} that came without a ready request: transfer {frame['id']}. "
              f"This receive uses --ready, so {self.partner} must send with --ready too, with aamio-files 0.6 or later.",
              flush=True)
        address, self.address = self.address, reply
        try:
            with self.briefly(READY_ASK):
                self.send(response("decline", frame))
        except STOPPED as error:
            self.drop(error)
            print(f"{self.partner} was not told of it. {error}", file=sys.stderr, flush=True)
        finally:
            self.address = address

    def wait(self, kinds, seconds, agreement=None):
        """The next frame of the kinds asked for. While a receive waits to be asked whether it is ready, as while a send
        asks, a request to the service that gets no answer is given up soon and made again."""
        if kinds != ("offer",) or not getattr(self, "ready_only", False) or getattr(self, "asking", False):
            return self.frames(kinds, seconds, agreement)
        self.asking = True
        try:
            return self.frames(kinds, seconds, agreement)
        finally:
            self.asking = False

    def frames(self, kinds, seconds, agreement=None):
        end = time.monotonic() + seconds
        backoff = 0.5
        handshake = kinds == ("offer",) and getattr(self, "ready_only", False)
        # The request answered last, as (v, id, sha256): the offer it announced is the one taken. A sender that starts
        # again asks with a new id, and is answered in place of the one that went away.
        asked = None
        answers = {}
        declined = 0
        closes = end
        if handshake:
            kinds = ("ready_request", "offer")
        while time.monotonic() < end:
            if not self.pending:
                # An inbox that could not be renewed is read on while it holds, and presence is tried again soon.
                with self.briefly(READY_ASK) if getattr(self, "asking", False) else nullcontext():
                    self.keep_inbox()
                    if "offer" in kinds and self.follows_inbox:
                        # The runtime handles the refresh interval and backs off on refusal.
                        self.runtime.publish_presence()
                outcome = self.read_batch(end)
                if outcome != "messages":
                    delay = backoff if outcome == "again" else 0.25
                    time.sleep(min(delay, max(0, end - time.monotonic())))
                backoff = min(8, backoff * 2) if outcome == "again" else 0.5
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
            if handshake or frame["kind"] == "ready":
                seq = entry.get("seq")
                if type(reader.floor) is not int or reader.floor < 0 or type(seq) is not int or seq <= reader.floor:
                    continue
                identity = (frame["v"], frame.get("id"), frame.get("sha256"))
                if frame["kind"] == "offer":
                    # Validate before rebinding an address or advancing the durable checkpoint.
                    try:
                        (storage if frame["v"] == 3 else files).inspect(frame)
                    except (ValueError, TypeError):
                        continue
                if frame["kind"] == "ready_request":
                    # Not after the wait that was asked for, where only an offer already announced is waited for.
                    if (time.monotonic() >= closes or answers.get(identity, 0) >= READY_ANSWERS
                            or sum(answers.values()) >= READY_TOTAL):
                        continue
                if frame["kind"] == "ready" and reply != self.address:
                    continue
            if self.runtime.peers.get(reply, self.key) != self.key:
                # The signature proves who names the address, not who holds it: an address another key is bound to
                # is not answered and not rebound, as in a read. Said once for the address, since the receiver
                # otherwise waits on without a word.
                if reply not in self.held_by_others:
                    self.held_by_others.add(reply)
                    print(f"Skipped a message from {self.partner}: it names the reply address {reply}, which this home "
                          "has bound to another key. Nothing was sent there. The partner can send from another channel.",
                          file=sys.stderr, flush=True)
                continue
            if handshake and frame["kind"] == "offer" and identity != asked:
                if declined < READY_DECLINES:
                    declined += 1
                    self.decline_unasked(frame, reply)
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
                    print(f"The reply address from {self.partner} is not saved in this home ({error}). The transfer "
                          "continues. Run aamio read to bind the address before a send --reply-to to it.",
                          file=sys.stderr, flush=True)
            if frame["kind"] == "ready_request":
                asked = identity
                answers[identity] = answers.get(identity, 0) + 1
                self._ready_deadline = end
                try:
                    with self.briefly(READY_ASK):
                        self.send(response("ready", frame))
                except RuntimeError as failed:
                    # No answer to the answer. If it did not come through the partner asks again, and is answered again.
                    if not self.drop(failed):
                        raise
                finally:
                    del self._ready_deadline
                # The partner offers as soon as it hears this. An answer in the last second of the wait was followed by
                # an offer nobody took, and both sides ended without knowing (the review of 1 January 2027).
                end = max(end, time.monotonic() + READY_GRACE)
                continue
            if frame["kind"] == "offer":
                self.runtime.save_json(self.checkpoint, {"w": reader.channel.w, "instance": reader.instance, "seq": entry["seq"]})
            return frame
        raise TimedOut("Timed out waiting for " + "/".join(kinds) + ". Check both terminals.")

    def start_fresh(self):
        """What the channels hold now came before this receive started: an offer among it is passed over, as one a
        sender gave up on may be (the field test of 9 December 2026). The service's count of the thread marks it,
        so no clock is asked. Without that count an old offer would be taken for a new one, so it is asked for until it
        comes."""
        if not getattr(self, "ready_only", False) or getattr(self, "asking", False):
            return self.set_floor()
        # A receive that waits to be asked: its first reads are part of the handshake too.
        self.asking = True
        try:
            return self.set_floor()
        finally:
            self.asking = False

    def set_floor(self):
        end, backoff = min(time.monotonic() + self.timeout, getattr(self, "_ready_deadline", math.inf)), 0.5
        for reader in self.readers:
            while (answer := self.ask(reader, 0, 1)) is None:
                if time.monotonic() >= end:
                    raise TimedOut("Timed out waiting for aamio to answer.")
                time.sleep(min(backoff, max(0, end - time.monotonic())))
                backoff = min(8, backoff * 2)
            status, page = answer
            why = self.ended(reader, status, page)
            if why is not None:
                raise ChannelGone(why)
            if status == 200 and isinstance(page, dict) and type(page.get("count")) is int:
                reader.floor = page["count"]
            if ((getattr(self, "ready_only", False) or hasattr(self, "_ready_deadline"))
                    and (type(reader.floor) is not int or reader.floor < 0)):
                raise TransferError("Cannot establish a fresh inbox boundary for --ready.")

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
    return ("This version needs aamio 0.7.16 or later. The aamio loaded here is %s, from %s. "
            "Upgrade aamio in the active environment. For offline use, install verified wheels with --no-index. "
            "Check PYTHONPATH too. Nothing was sent or received."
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
            raise TransferError(f"{sent.get('via')} got no receipt for {frame['kind']}, and the partner may or may not have it. "
                                "Check aamio transport list before you try again.")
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
            raise TransferError(f"{self.partner}'s aamio did not take {frame['kind']} in a new session either. "
                                "Restart both sides and try again.")
        self.again.add(what)
        if ended == "not_stored":
            why = f"{self.partner}'s aamio did not take {frame['kind']}, because the session it went in had ended there."
        else:
            why = f"{self.partner}'s aamio does not know the session {frame['kind']} went in, and may or may not have it."
        print(why + " Sending it again in a new session.", file=sys.stderr, flush=True)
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
                    raise TransferError(f"No receipt for {frame['kind']} came from {self.partner}, and all the tries are used. "
                                        "The partner may or may not have it. Check aamio transport list before you try again.")
        for refusal in self.service.refused(self.pk):
            what = (refusal.get("session"), refusal.get("code"))
            if what in self.turned or refusal.get("code") not in TURNED_AWAY:
                continue
            self.turned.add(what)
            told = (f"{self.partner}'s aamio is told." if refusal.get("answered")
                    else f"{self.partner}'s aamio is not told over the transport.")
            print(f"A message from {self.partner} was turned away here: {TURNED_AWAY[refusal['code']]}. {told}",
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
        raise TransferError("Timed out waiting for " + "/".join(kinds) + ". Check both terminals.")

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
        route = f"{said['via']} (profile {said['profile']})"
        if not said["sealed"]:
            raise Refused(f"The route to {self.partner} over {route} is readable, and files are only sent sealed. "
                          "Bind the partner with a sealed profile.")
        if need > said["max_content"]:
            most = max(0, 3 * ((said["max_content"] - carried_size(0)) // 4))
            raise Refused(f"The file is too large for {route}: {offer['size']} bytes, and at most {most} bytes fit in one "
                          f"message there with frames of {said['frame']} bytes. Nothing was sent.")
        # The time the frames take is the least a transfer takes, and what the owner's limit is held against: a file
        # whose frames alone take longer cannot arrive within it. Frames lost on a slow medium are sent again, and
        # every message waits for its turn, so a transfer takes longer (9 December 2026: Zigbee took three times it).
        seconds = self.least(offer["size"])
        if seconds > self.max_seconds:
            raise Refused(f"The frames take {spoken(seconds)} over {route}, and the limit is {self.max_seconds} s. "
                          "Raise it with --max-seconds, or send a smaller file. Nothing was sent.")
        print(f"Over {said['via']}: the frames take {spoken(seconds)} on the medium. "
              "Waiting and frames sent again come on top.", flush=True)

    def phase_seconds(self, timeout, size):
        """The wait for the file and its receipt: as long as asked, and at least three times what a send of it waits."""
        return max(timeout, math.ceil(3 * self.limits(carried_size(size))["seconds"]))

    def answer_seconds(self, timeout):
        """The wait for the receipt of this side's last message: as long as asked, and at least three times what a send
        of a small message waits on the medium."""
        return max(timeout, math.ceil(3 * self.limits(SMALL_CONTENT)["seconds"]))

    def describe(self, offer):
        return f"Via: {self.service.limits(self.pk)['via']}, {spoken(self.least(offer['size']))} on the medium"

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
    where, service = ((f"Shared folder: {store.host}", "The sync service") if store.provider == "folder"
                      else (f"External storage: {store.provider} ({store.host})", "The service"))
    print(f"{where}. {service} can see your IP address, the time and the size of the encrypted file.", flush=True)


def _ask_line(question):
    print(question, end="", flush=True)
    # input() also returns a partial line at EOF. Require a submitted answer. Read as bytes: the answers are ASCII, and a
    # byte order mark is the same three bytes whatever code page Python would read the pipe in.
    line = getattr(sys.stdin, "buffer", sys.stdin).readline()
    if isinstance(line, bytes):
        line = line.decode("utf-8", "replace")
    return line if line.endswith("\n") else ""


def _accepts(question, confirm=_ask_line):
    try:
        line = confirm(question + " [y/N] ")
    except EOFError:
        return False
    if not isinstance(line, str):
        return False
    # Windows PowerShell 5.1 puts a byte order mark before what it pipes when its window is UTF-8, and one more when
    # $OutputEncoding is UTF-8. Nobody typed it.
    line = line.lstrip("\ufeff")
    return line.isascii() and line.strip(" \t\r\n").lower() in {"y", "yes", "ja"}


def send_file(link, addon, path, timeout, log=NO_LOG, *, provider=None, allow_storage=False, ready=False):
    path = path.resolve(strict=True)
    store = None
    if path.stat().st_size > files.LIMIT and not isinstance(link, CarriedLink):
        provider = storage.selected(provider)
        if provider == "off":
            raise Refused("The file is larger than 16 KiB, and external storage is off.")
        try:
            store = storage.destination(provider, storage.seconds_for(timeout))
            offer = storage.offer(path, provider)
        except ValueError as exc:
            raise Refused(str(exc)) from exc
        storage_notice(store)
        if not storage.allowed(provider, link.key, allow_storage):
            approved = sys.stdin.isatty() and _accepts(
                f"Allow upload of {offer['name']} via {provider} after "
                f"{link.partner} ({link.key}) accepts?"
            )
            if not approved:
                raise Refused("External storage is not approved for this partner. Nothing was sent.")
    else:
        offer = addon.call("offer", path)
    link.before_offer(offer)
    try:
        if ready:
            if isinstance(link, CarriedLink):
                raise Refused("--ready requires an inbox channel.")
            link.await_ready(offer, timeout)
        link.send(offer)
    except LookupError as error:
        raise TransferError(f"No confirmed route to {link.partner} was found. The offer was not sent. {error}") from error
    log.event("offer_sent", offer)
    print(f"Offer sent to {link.partner}: {offer['name']} ({offer['size']} bytes), transfer {offer['id']}.", flush=True)
    try:
        # saved at once: the partner has the file from an offer before this one, whose receipt was lost on the way.
        decision = link.wait(("accept", "decline", "saved") if store else ("accept", "decline"), timeout, offer)
    except TimedOut as error:
        if store is None:
            raise
        # An aamio-files from before format 3 passes the offer over without a word on either side.
        raise TransferError(f"{error} If {link.partner} has an older aamio-files, it does not take files over 16 KiB.") from error
    if decision["kind"] == "decline":
        log.event("declined_by_peer")
        print("The receiver declined. No file content was sent.")
        # The receipt the core owes for the answer goes out before the transport stops.
        unconfirmed(link, (), timeout)
        return False
    if decision["kind"] == "saved":
        unconfirmed(link, (), timeout)
        print(f"{link.partner} already has the file, so it was not uploaded again.")
        return confirmed(link, offer, log)
    log.event("accepted")
    try:
        packet = storage.pack(path, offer, store) if store else addon.call("pack", path, compact(offer))
    except (TransferError, OSError, ValueError):
        link.send(response("cancel", offer))
        if unconfirmed(link, ("cancel",), timeout):
            print(f"{link.partner} has not acknowledged the cancellation, and may still be waiting for the file content.",
                  file=sys.stderr, flush=True)
        raise
    if store:
        # The upload took its time, and the partner answers at the address this message names.
        link.keep_inbox()
    link.send(packet)
    log.event("data_sent")
    try:
        result = link.wait(("saved", "failed"), link.phase_seconds(timeout, offer["size"]), offer)
    except (TransferError, OSError, RuntimeError) as e:
        again = (f" Send the same file again while {link.partner} is receiving. If {link.partner} already has it, the "
                 "confirmation comes without a new upload.") if store else ""
        raise TransferError(f"The file content was sent. Saving is not confirmed. {e}{again}") from e
    # The partner's last word has come. The receipt the core owes for it is queued now, and goes out before the
    # transport stops: the partner waits for it before it leaves.
    unconfirmed(link, (), timeout)
    if result["kind"] == "failed":
        log.event("failed_by_peer")
        discard(store, packet, log)
        raise TransferError("The receiver could not save and check the file.")
    confirmed(link, offer, log)
    discard(store, packet, log)
    return True


def confirmed(link, offer, log):
    log.event("saved_receipt")
    print(f"Received by {link.partner}: {offer['name']}  SHA-256 {offer['sha256']}", flush=True)
    return True


def discard(store, packet, log):
    """The partner has answered, and fetches the encrypted file no more: it is deleted where it was uploaded. Without an
    answer it is left until it expires, since the partner may still be fetching it. How this goes changes nothing that
    was decided before it. One that is not confirmed may have been done all the same, with only the word of it lost."""
    if store is None:
        return
    try:
        if not store.delete(packet["object"]):
            return
    except ValueError as error:
        log.event("deletion_unconfirmed", detail=str(error))
        print(f"Deletion of the encrypted file was not confirmed. {error} The copy may remain until it expires.",
              file=sys.stderr, flush=True)
        return
    log.event("object_deleted")
    print("The encrypted file is deleted from the storage service.", flush=True)


def receive_file(link, addon, directory, timeout, confirm=_ask_line, rules=(), log=NO_LOG, *,
                 provider=None, allow_storage=False, ready=False):
    directory = directory.resolve(strict=True)
    if not directory.is_dir():
        raise TransferError("Choose an existing receiving folder.")
    if ready:
        if isinstance(link, CarriedLink):
            raise Refused("--ready requires an inbox channel.")
        link.enable_ready()
    link.start_fresh()
    print(f"Waiting for a file offer from {link.partner} ...", flush=True)
    proposed = link.wait(("offer",), timeout)
    external = proposed.get("v") == 3
    offer = storage.inspect(proposed) if external else addon.call("inspect", compact(proposed))
    log.event("offer_received", offer)
    store = stored = None
    if external:
        provider = storage.selected(provider)
        try:
            if isinstance(link, CarriedLink):
                raise Refused("External storage is not used for a partner on a local transport.")
            if provider != offer["provider"]:
                raise Refused(f"{link.partner} offers the file through {offer['provider']}, and {provider} is chosen here. "
                              "Choose the same one at both ends with --big-files-storage.")
            if not (storage.allowed(provider, link.key, allow_storage) if rules else sys.stdin.isatty()):
                raise Refused("External storage is not approved for this partner.")
            store = storage.destination(provider, storage.seconds_for(timeout))
            if provider == "folder" and directory.is_relative_to(store.root):
                raise Refused("Choose a private receiving folder outside the shared folder.")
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
    print(f"Sender: {link.partner} ({link.key})\n" + (f"Reply address: {reply}\n" if isinstance(reply, str) else "") +
          f"Transfer: {offer['id']}\n"
          f"File: {offer['name']} ({offer['size']} bytes)\n" + (via + "\n" if isinstance(via, str) else "") +
          f"SHA-256: {offer['sha256']}\nDestination: {directory / offer['name']}", flush=True)
    if rules:
        # The owner's own rules answer in place of the question; an offer none of them fits is declined.
        approved, why = accept_rules.decide(rules, offer)
        if not (approved and taken):
            print(("Accepted: " if approved else "Declined: ") + why, flush=True)
    if taken and (not rules or approved):
        approved, why = False, "the name is in use in the receiving folder"
        print(f"Declined: the receiving folder has another file named {offer['name']}, and it is not overwritten. "
              f"Move it or choose another folder, and ask {link.partner} to send again.", flush=True)
    elif not rules:
        why = "the question on the terminal"
        question = (f"The same file is already here. Send a receipt to {link.partner}?" if stored
                    else f"Download via {provider} and save this file?" if external
                    else "Accept and save this file?")
        approved = _accepts(question, confirm)
    log.event("approved" if approved else "declined", rule=why)
    if not approved:
        link.send(response("decline", offer))
        print("Declined.")
        if unconfirmed(link, ("decline",), timeout):
            print(f"{link.partner} has not acknowledged the decline. It is in the outbox and is sent again the next time aamio "
                  f"runs in this home, and arrives only while the command at {link.partner} is still waiting.", file=sys.stderr, flush=True)
        return False
    if stored:
        log.event("saved_local", path=stored["path"], already=True)
        print("The file was already here, and is checked:", stored["path"], flush=True)
    else:
        stored = fetch(link, addon, offer, store, directory, timeout, log)
        log.event("saved_local", path=stored["path"])
        print("Saved and checked:", stored["path"], flush=True)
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
        raise Unconfirmed(f"The file is saved and checked here, but it is not confirmed that {link.partner} has been told. "
                          f"{error}") from error
    if left:
        log.event("receipt_unconfirmed")
        raise Unconfirmed(f"The file is saved and checked here, but {link.partner} has not acknowledged the message about it "
                          f"after {waited} s. The message is in the outbox and is sent again the next time aamio runs in this "
                          f"home, for example with aamio read --wait 25. It arrives only while the command at {link.partner} is "
                          f"still waiting. If that has ended, aamio at {link.partner} does not take the message, and "
                          f"{link.partner} must be told in another way that the file is saved.")
    if getattr(link, "confirms", False) is True:
        print(f"{link.partner} has acknowledged that the file is saved.", flush=True)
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
        raise TransferError("The sender cancelled before the file content was sent.")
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
            print(f"{link.partner} has not acknowledged the message that saving failed, and may still be waiting.",
                  file=sys.stderr, flush=True)
        raise
    return stored


def open_channel(runtime, partner, ttl, handover_to=None):
    """A channel only the partner may write to, its address handed over sealed and signed when handover_to names where."""
    peer = runtime.partner_by_key(partner) or runtime.partner_by_name(partner)
    if not peer:
        raise TransferError("Unknown partner. Register the confirmed public key with aamio partner add.")
    opened = runtime.open_channel_with(peer["key"], ttl, "files-%d" % int(time.time()), handover_to)
    channel = runtime.channels[opened["label"]]
    until = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(channel.expire_at))
    print(f"Channel opened for {peer['name']}: {channel.label}, address {channel.w}, expires {until}.", flush=True)
    if handover_to:
        print(f"The address was sent sealed and signed to {handover_to}.", flush=True)
    else:
        print("The address was not sent to anyone. aamio uses an address only when it comes in a signed message, "
              "so give it with --handover-to, or in another way the partner can use.", flush=True)
    return channel


def run():
    from aamio import addons
    from aamio.cli import _given_back, _marked
    from aamio.runtime import Runtime, home_dir
    from .v2 import cli as v2
    parser = argparse.ArgumentParser(prog="aamio-files", description=(
        "Send one file to a confirmed AAMIO partner, or receive one: up to 16 KiB directly, and up to 16 MiB over the "
        "inbox through encrypted external storage both partners approve. Choose --v2 at both ends to be able to resume a "
        "file of up to 1 MiB over a sealed transport."))
    consent_help = ("At [y/N], type y, yes or ja and press Enter to accept. Case does not matter. Enter alone, any other "
                    "answer and end of input decline. External storage cannot be approved with piped input.")
    parser.epilog = consent_help
    parser.add_argument("--home", type=Path, default=Path(home_dir()))
    parser.add_argument("--channel", default="inbox", help="a receiving channel of its own, for example the one from a poke")
    parser.add_argument("--timeout", type=int, default=180, help="seconds for each wait (default 180)")
    parser.add_argument("--log", type=Path, metavar="FILE",
                        help="write one JSON line for each event of the transfer to this file; without it no log is written")
    modes = parser.add_subparsers(dest="mode", required=True)
    send = modes.add_parser("send", allow_abbrev=False, help="offer a file to a partner", epilog=consent_help)
    send.add_argument("partner")
    send.add_argument("file", type=Path)
    send.add_argument("--reply-to", help="the partner's known write address: from a confirmed answer to a poke, or the one "
                                         "receive shows as Reply address when the partner has sent an offer")
    send.add_argument("--max-seconds", type=int, default=MAX_SECONDS,
                      help="over a local transport: stop before the offer when the frames alone would take longer on the medium (default 600)")
    receive = modes.add_parser("receive", allow_abbrev=False, epilog=consent_help,
                               help="wait for an offer and confirm on the terminal, or use --v2 and --allow")
    receive.add_argument("partner")
    receive.add_argument("directory", type=Path)
    receive.add_argument("--accept-if", action="append", default=[], metavar="RULE",
                         help="accept without a question when the offer fits, for example name=report-*.txt,max-bytes=4096 "
                              "or sha256=...; may be given more than once, and an offer no rule fits is declined")
    receive.add_argument("--open-channel", action="store_true",
                         help="open a new channel only the partner may write to, and wait for the offer there")
    receive.add_argument("--ttl", type=int, help="the lifetime of the channel from --open-channel, 30 to 3600 seconds (default 1800)")
    receive.add_argument("--handover-to", metavar="ADDRESS",
                         help="with --open-channel: send the channel's address sealed and signed to this write address")
    for command in (send, receive):
        command.add_argument("--ready", action="store_true",
                             help="on both inbox endpoints, exchange a fresh signed ready signal before the offer")
        command.add_argument("--big-files-storage", choices=(*storage.PROVIDERS, "off"),
                             help="storage for files over 16 KiB, up to 16 MiB (AAMIO_BIG_FILES_STORAGE, default aisense)")
        command.add_argument("--allow-storage", action="store_true",
                             help="approve the chosen storage for this partner once. The service can see your IP address")
    v2.arguments(modes, send, receive)
    # A 43-character public key may start with '-'. Use the pinned core's escape
    # for argparse, then restore every field (including a key-shaped filename).
    args = parser.parse_args(_marked(sys.argv[1:]))
    for field, value in vars(args).items():
        if isinstance(value, Path):
            value = Path(_given_back(str(value)))
        setattr(args, field, _given_back(value))
    if args.timeout < 1 or args.timeout > 3600:
        parser.error("--timeout must be from 1 to 3600 seconds")
    if v2.selected(args, parser):
        if getattr(args, "ready", False):
            parser.error("--ready is only for inbox transfers, not --v2.")
        if getattr(args, "big_files_storage", None) or getattr(args, "allow_storage", False):
            parser.error("--v2 does not use external storage. Remove the storage options.")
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
            parser.error("--open-channel opens a channel itself, so it cannot be used with --channel")
        if not args.open_channel and (args.ttl is not None or args.handover_to is not None):
            parser.error("--ttl and --handover-to are used only with --open-channel")
        if args.ttl is not None and not 30 <= args.ttl <= 3600:
            parser.error("--ttl must be from 30 to 3600 seconds")
        if args.handover_to is not None and not ADDRESS.fullmatch(args.handover_to):
            parser.error("--handover-to is a write address: 20 characters from a-z and 2-7")
    if args.mode == "send" and args.max_seconds < 1:
        parser.error("--max-seconds is a whole number of seconds, at least 1")
    home = args.home.expanduser().resolve()
    if not (home / "key").is_file():
        parser.error("Choose an existing AAMIO home. Run aamio init before the first use.")
    # Where the core runs it: enabled in the home, or named in AAMIO_ADDONS as a checkout is (the field test of 9 December).
    if not any(getattr(module, "NAME", None) == "files" for module in addons.loaded(str(home))):
        parser.error("Enable the add-on in this home first, with aamio addon enable files.")
    runtime = Runtime(home=str(home))
    try:
        addon = Addon(home)
        peer = runtime.partner_by_key(args.partner) or runtime.partner_by_name(args.partner)
        if not peer:
            raise TransferError("Unknown partner. Register the confirmed public key with aamio partner add.")
        if runtime._bound_partner(peer["key"]) is not None:
            if args.ready:
                raise Refused("--ready requires an inbox channel.")
            # A partner bound to a transport is reached over it, as aamio send reaches it, and never over HTTPS.
            if args.channel != "inbox" or getattr(args, "open_channel", False) or getattr(args, "reply_to", None):
                raise Refused(f"{peer['name']} is bound to a local transport, and --channel, --open-channel and --reply-to "
                              "are only for inboxes over HTTPS. Nothing was sent.")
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
                    raise TransferError("The chosen channel is unknown, expired or inactive.")
            link = Link(runtime, args.partner, channel, args.timeout, getattr(args, "reply_to", None))
            where = channel.label
        log = TransferLog(args.log, args.mode, link.partner, link.key)
        log.event("start", channel=where)
        try:
            if args.mode == "send":
                ok = send_file(link, addon, args.file, args.timeout, log=log,
                               provider=provider, allow_storage=args.allow_storage, ready=args.ready)
            else:
                ok = receive_file(link, addon, args.directory, args.timeout, rules=rules, log=log,
                                  provider=provider, allow_storage=args.allow_storage, ready=args.ready)
        except BaseException as error:
            log.event("error", error=error.__class__.__name__, detail=str(error)[:300])
            raise
        log.event("end", ok=bool(ok))
        return 0 if ok else 2
    finally:
        runtime.release()


def main():
    # A file or a partner may have a name in any script. In the locale's code page it comes out garbled on a pipe on
    # Windows, where the console and the Node and PHP editions give UTF-8, so this program writes UTF-8 wherever its
    # output goes.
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
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())

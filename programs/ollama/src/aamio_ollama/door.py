"""The door: how a key nobody listed reaches this partner, in the open mode.

A partner's question comes over its route, through the core, and its answer goes back the same way. A key nobody
listed is no partner and has no route, and nothing it sends goes near the home's partners, its outbox or its state. It
writes to the door instead: an inbox of this partner's own at the aamio service, opened with the home's key, that takes
any signed key and asks proof of work of whoever writes. What comes there is read here, and answered from here to the
address the message named, sealed to the key that signed it.

Three things a stranger would otherwise decide, and does not:

  - How long this machine works for one message. An inbox may require proof of work of whoever writes to it, up to 32
    bits, which is hours of it. So the gate of an address is read before every message that goes there, and when it
    requires more than open_work_bits the message is not sent. The work that is done has thirty seconds.
  - Whether the door has room. An inbox takes 200 messages in its life, and lives an hour. A new door is opened when
    the one in use has taken most of them or has less than 25 minutes left, and the older ones are read until they run
    out, so an address this partner gave out is good for at least that long. At most twelve are read at once.
  - How many questions the model gets. jobs.py counts them by the key and by the day.

A poke is how a key that has no address for this partner asks for one: a post on the board, tagged with the prefix of
this partner's key. With poke on, the board is asked for them, and worker.py greets each with the door's address.

Reading waits at the service and not here: one call for each door, held there until something comes, and one for the
pokes. Each is a thread of its own with a client of its own, and all they do is hand what came to the worker.
"""

import json
import os
import queue
import threading
import time

from aamio import gate as aamio_gate
from aamio.client import DEFAULT_BOARD, DEFAULT_HOST
from aamio.crypto import hash_prefix, thread_signing_input

DOOR_TTL = 3600        # the longest an inbox lives at the service
HAND_OUT_LEFT = 1500   # a door with less than this left is no longer the one handed out
HAND_OUT_TAKEN = 150   # nor is one that has taken this many of the 200 messages an inbox holds
PER_KEY = 40           # messages one key may write to one door
MOST_DOORS = 12        # doors read at once: each is a call held at the service, and a crowd that fills doors makes many
WORK_SECONDS = 30      # the longest the proof of work for one message may take here
WAIT = 25              # seconds a read is held at the service
RETRY = (5, 10, 30, 60)   # seconds between tries while the service does not answer
BUSY = 30              # seconds before the next try after the service said too many requests
QUIET = 2.0            # a call that brought nothing is not made again sooner than this after it was made


def board_for(config, host):
    """The board pokes are asked for at, and what is wrong or None: (board, problem).

    Pokes are posts on a board, and the board is named apart from the service: in the configuration, or in AAMIO_BOARD
    as for every aamio client. With a service of one's own and no board named, the client's board is the public one,
    and a poke there would be answered with a door that nobody there can reach. So that is asked for, not assumed."""
    named = config.board or os.environ.get("AAMIO_BOARD")
    if named:
        return named.rstrip("/"), None
    if host.rstrip("/") != DEFAULT_HOST:
        return None, ("poke asks a board for pokes, and with the service at %s the board must be named too: set board in the configuration, "
                      "or AAMIO_BOARD" % host.rstrip("/"))
    return DEFAULT_BOARD, None


class Door:
    def __init__(self, config, keys, jobs, client_factory, clock=time.time, log=None, wait=WAIT):
        self.config = config
        self.keys = keys
        self.jobs = jobs
        self.client_factory = client_factory
        self.client = client_factory()
        self.clock = clock
        self.log = log or (lambda line: None)
        self.wait = wait
        self.prefix = hash_prefix(keys.public)
        self.stopping = threading.Event()
        # What the threads hand over: ("message", door, message), ("gone", door, why) and ("poke", post).
        self.heard = queue.Queue()
        self.reading = set()
        # How far each door is read, and the pokes: kept here so that a read taken up again goes on from where it was.
        self.cursors = {}
        self.poke_cursor = 0
        self.retry_at = 0.0

    # ------------------------------------------------------------------ opening and closing

    def open(self):
        """Read the doors that still stand from before, open one if none can be handed out, and ask for pokes."""
        for row in self.jobs.doors():
            self._read(row["w"], row["read_key"], row["cursor"], row["expire_at"])
        self.tend()
        if self.config.poke:
            try:
                cursor = int(self.jobs.kept("poke_cursor") or 0)
            except ValueError:
                cursor = 0
            threading.Thread(target=self._pokes, args=(cursor,), daemon=True, name="aamio-ollama-pokes").start()
        return self

    def close(self):
        """The threads end with their call at the service, within the time it is held there. The doors stand: an
        address given out is good until its inbox runs out, and the next start reads them again."""
        self.stopping.set()

    def tend(self):
        """The address of the door to hand out now, or None when there is none and one could not be opened.

        A new one is opened when the newest has little time or little room left. Time is counted on this machine's
        clock from when the door was opened, with the lifetime the service gave it."""
        now = self.clock()
        rows = self.jobs.doors()
        newest = rows[-1] if rows else None
        if newest is not None and newest["expire_at"] - now > HAND_OUT_LEFT and newest["taken"] < HAND_OUT_TAKEN:
            return newest["w"]
        if len(rows) >= MOST_DOORS:
            # Doors fill when many write, and each one read is a call held at the service. Past this many no new one
            # is opened: the newest takes what it still has room for, and a new one comes when an old one has run out.
            return newest["w"]
        if time.monotonic() >= self.retry_at:
            require = {"per_key": PER_KEY}
            if self.config.open_gate_bits:
                require["pow"] = {"bits": self.config.open_gate_bits}
            status, data, read_key, w = self.client.open_thread(DOOR_TTL, ["*"], {"require": require})
            if status == 201 and isinstance(data, dict):
                try:
                    lives = int(data["expire_at"]) - int(data["created_at"])
                except (KeyError, TypeError, ValueError):
                    lives = DOOR_TTL
                expire_at = int(now) + lives
                try:
                    self.jobs.door_add(w, read_key, expire_at)
                except BaseException:
                    # A door that is not written down is one nobody reads, and it would stand at the service for an
                    # hour. It is taken down again, and the next is opened in a while and not at every turn.
                    self.retry_at = time.monotonic() + BUSY
                    try:
                        self.client.delete(w, read_key)
                    except Exception:
                        pass
                    raise
                self._read(w, read_key, 0, expire_at)
                self.log("the door is %s for the next %d minutes: any signed key may write there%s"
                         % (w, lives // 60, ", with %d bits of proof of work" % self.config.open_gate_bits if self.config.open_gate_bits else ""))
                return w
            self.retry_at = time.monotonic() + BUSY
            self.log("a new door could not be opened (%s): tried again in %d s" % (status, BUSY))
        return newest["w"] if newest is not None else None

    # ------------------------------------------------------------------ what comes in

    def events(self, wait=0):
        """Wait only for the first event. Drain the rest in order without another timeout."""
        found = []
        if wait > 0:
            try:
                found.append(self.heard.get(timeout=wait))
            except queue.Empty:
                return found
        while True:
            try:
                found.append(self.heard.get_nowait())
            except queue.Empty:
                return found

    def _read(self, w, read_key, cursor, expire_at):
        if w in self.reading:
            return
        self.reading.add(w)
        threading.Thread(target=self._reader, args=(w, read_key, int(cursor), int(expire_at)), daemon=True, name="aamio-ollama-door-" + w[:6]).start()

    def _breathe(self, began):
        """After a call that brought nothing. The service holds such a call until something comes or its time is out,
        so the next one follows at once. A service that answers at once with nothing would be asked without a pause,
        and so the next call waits out what is left of QUIET since this one was made."""
        left = QUIET - (time.monotonic() - began)
        if left > 0:
            self.stopping.wait(left)

    def _pause(self, status, tries):
        """Wait before the next try: longer each time while nothing answers, and half a minute when told too many."""
        self.stopping.wait(BUSY if status == 429 else RETRY[min(tries, len(RETRY) - 1)])

    def _reader(self, w, read_key, cursor, expire_at):
        """One door, read until it runs out. The service says when: a door is not dropped by this machine's clock
        until a minute past the time, since the two clocks need not agree."""
        client = self.client_factory()
        self.cursors[w] = cursor
        try:
            while not self.stopping.is_set():
                try:
                    self._read_until_gone(client, w, read_key, expire_at)
                    return
                except Exception as error:
                    # A door nobody reads looks open and answers nothing. Whatever went wrong that nothing here
                    # foresaw is said, and the read is taken up again where it was.
                    self.log("reading the door %s failed with %s: %s. It is read again in %d s" % (w, error.__class__.__name__, error, RETRY[0]))
                    self.stopping.wait(RETRY[0])
        finally:
            self.reading.discard(w)

    def _read_until_gone(self, client, w, read_key, expire_at):
        tries = 0
        while not self.stopping.is_set():
            cursor = self.cursors[w]
            if self.clock() > expire_at + 60:
                self.heard.put(("gone", w, "it ran out"))
                return
            began = time.monotonic()
            status, data = client.read(w, read_key, after=cursor, wait=self.wait, limit=20)
            if status == 200 and isinstance(data, dict) and data.get("exists") is not False:
                tries = 0
                if not data.get("messages"):
                    self._breathe(began)
                for message in data.get("messages") or []:
                    if not isinstance(message, dict):
                        continue
                    try:
                        self.cursors[w] = max(self.cursors[w], int(message.get("seq") or 0))
                    except (TypeError, ValueError):
                        pass
                    self.heard.put(("message", w, message))
                continue
            if status in (404, 410) or (status == 200 and isinstance(data, dict)):
                self.heard.put(("gone", w, "the service says it is no longer there (%s)" % status))
                return
            self._pause(status, tries)
            tries += 1

    def _pokes(self, cursor):
        """The posts on the board for this partner's prefix, as they come. Only posts that carry the work the board
        advises are asked for, so a poke costs the one who pokes something. Taken up again when it fails, as a door's
        read is: pokes nobody asks for are pokes nobody answers."""
        client = self.client_factory()
        self.poke_cursor = cursor
        while not self.stopping.is_set():
            try:
                self._ask_for_pokes(client)
                return
            except Exception as error:
                self.log("asking the board for pokes failed with %s: %s. It is asked again in %d s" % (error.__class__.__name__, error, RETRY[0]))
                self.stopping.wait(RETRY[0])

    def _ask_for_pokes(self, client):
        tag = "poke." + self.prefix
        bits = None
        tries = 0
        while not self.stopping.is_set():
            cursor = self.poke_cursor
            if bits is None:
                status, described = client.board_descriptor()
                bits = aamio_gate.board_advised_bits(described) if status == 200 else None
                if bits is None:
                    self._pause(status, tries)
                    tries += 1
                    continue
            began = time.monotonic()
            status, data = client.board_find({"tags": [tag], "after": cursor, "wait": self.wait, "min_work_bits": bits}, wait=self.wait)
            if status == 200 and isinstance(data, dict):
                tries = 0
                if not data.get("posts"):
                    self._breathe(began)
                for post in data.get("posts") or []:
                    if isinstance(post, dict):
                        self.heard.put(("poke", post))
                # The board's own cursor, also when it is lower than the one sent: a board that started over says so
                # by handing back the one to keep.
                if isinstance(data.get("next"), int):
                    self.poke_cursor = data["next"]
                continue
            if status == 400:
                # The board refuses the filter: what it advises may have changed. Ask it again what that is.
                bits = None
            self._pause(status, tries)
            tries += 1

    # ------------------------------------------------------------------ what goes out

    def send(self, to, key, body):
        """One message to an address, sealed to a key and signed, with the work the address requires when that is no
        more than this partner does for a message. (outcome, detail):

            stored    the service took it, and detail is what it called it
            unknown   it went out, and no answer came or one that does not say: it may have arrived
            later     nothing went: the gate of the address could not be read now, or the service said too many
            gone      there is no inbox at the address
            refused   it will not go as things are, and detail says why

        later is said only of what is known not to have arrived, so whoever calls may try again. unknown is never tried
        again by itself: a message the service took and something on the way back answered 502 to was sent once more,
        and came twice (a review of 5 December 2026).
        """
        client = self.client
        try:
            envelope = self.keys.seal(key, json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        except Exception as error:
            # A key can sign, so that the service takes what it writes, and still be one nothing can be sealed to: a
            # point outside the group that sealing works in. Whoever makes such a key gets no answer, and no more
            # comes of it: asked of nothing, it is refused here.
            return "refused", "seal: the message could not be sealed to this key (%s)" % error.__class__.__name__
        checked = client.gate_timed(to)
        status, gate, left = checked
        if status in (404, 410):
            return "gone", "there is no inbox at the address (%d)" % status
        if status != 200 or not isinstance(gate, dict):
            return "later", "the gate of the address could not be read (%s)" % status
        try:
            plan = aamio_gate.plan(gate, to, client.host, left)
            bits = int(plan.get("bits") or 0)
        except aamio_gate.GateStop as stop:
            return "refused", "gate: %s" % stop
        except Exception as error:
            # The gate is what the owner of the address set. One that cannot be planned for is one not written to.
            return "refused", "gate: it could not be planned for (%s)" % error.__class__.__name__
        if bits > self.config.open_work_bits:
            if plan.get("required"):
                return "refused", ("work: the address requires %d bits of proof of work, and this partner does at most %d for a message"
                                   % (bits, self.config.open_work_bits))
            # Work the address only advises is left undone when it is more than this partner does.
            bits = 0
        work = None
        if bits:
            work = aamio_gate.solve(to, self.keys.public, envelope, bits, deadline=time.monotonic() + WORK_SECONDS)
            if work is None:
                return "refused", "work: %d bits of proof of work were not found in %d seconds" % (bits, WORK_SECONDS)
        try:
            status, data = client.post(to, envelope, self.keys.public, self.keys.sign(thread_signing_input(to, envelope)), "application/json", work,
                                       expect=getattr(checked, "instance", None) or "open")
        except Exception as error:
            # From here on the message may have gone, whatever went wrong on the way back.
            return "unknown", "the send failed with %s after the message may have gone" % error.__class__.__name__
        said = data if isinstance(data, dict) else {}
        if status == 201:
            return "stored", str(said.get("id") or said.get("seq") or "")
        if status == 0 or 500 <= status < 600:
            # The message went out. A 5xx may be the service's own, from before it took anything, or a gateway's, from
            # after the service took the message: the two look the same from here.
            return "unknown", "%s after the message went out, so it may have arrived" % ("no answer came" if status == 0 else "the service answered %d" % status)
        if status in (404, 410, 412):
            return "gone", "the inbox whose gate was read is gone (%d)" % status
        if status == 429:
            # Too many requests is the service's own refusal, made before it takes anything.
            return "later", "the service answered 429 and took nothing"
        return "refused", "the service answered %d: %s" % (status, str(said.get("error") or "")[:160])

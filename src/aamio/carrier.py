"""One transport at work: frames in and out, envelopes delivered, receipts awaited.

A Carrier joins a running TransportProcess to the home's CarryState for the
partners bound to that transport, under one security profile. What comes in
is put together from its frames and given to the state, which decides; what
the state answers goes back to the address it came from. What goes out is cut
into the frames the medium takes and given to the transport within its room.

A message is known by its mark (partner, session and counter), which outlives
the process. It is sent again with the same bytes until its receipt comes, as
long as its session can still take it; it is never sealed again or moved to
another session, so a copy is known as one (A4, A7). The bytes and the tries
are kept in the state, so a carrier on the same home after a restart goes on
with the same bytes and the tries that are left. It is confirmed only when its
receipt comes: when the tries run out without one, its outcome is unknown,
since it may still have arrived, and it is never reported as confirmed.

What came in is the state's until the program says it has it: inbox is what
the state keeps that the program has not taken, read as often as needed, and
take(mark) says the program has it. A crash before take offers it again.

An ask that no challenge answers in time is asked again with a new session,
since the old one may be in use at the other end. Nothing here decides whether
a message is taken: that is the state's, and the transport's word ends at
"handed over".

Where a partner is reached is learned only from what shows it is fresh: a
challenge to an ask of this party's, an open to a challenge of its own, or a
new message. An ask can be played again from anywhere, and a copy of a message
or a receipt can be sent again by anyone who heard it, so neither moves where
the partner is said to be: a replayed ask could otherwise lead every message
to a machine in range that never answers. An address known from before, as
the home keeps it, is where the first ask goes; when it has stopped answering,
every second ask goes to nobody in particular, as one did before anything was
known.
"""

import random
import time

from . import carry, carry_state
from .carry import CarryRefused
from .transport_host import Reassembly

UNVERIFIED_PER_SECOND = 20
# A receipt, a challenge or an open, sealed, is under 200 bytes: 192, 163 and 163. An ask is 147.
ANSWER_BYTES = 200
# What a sealed message adds to its content, rounded up: 262 bytes carry a body of about 110.
MESSAGE_BYTES = 160
# On a slow medium a turn is longer by a random part of up to half of it: two that began together, as two that both
# ask for a session at once, and lost each other's frames, would otherwise try again together for good.
JITTER = 0.5
# How much longer than the bare time on the medium a wait gives: a half-duplex medium takes turns, and what is heard
# has to be read before it is answered.
SLACK = 2.0
# A session a message went this many tries in without a receipt, with no later message in it confirmed, takes no new
# message: the partner may have started again and taken it as expired (A6.8), and a partner from before 28 November 2026
# answers no refusal over the medium (A7.1), so every message after would be lost in it too. The next one asks for a
# new session. A partner that sends receipts of kind 3 and 4 closes the session sooner, with the first of them.
UNANSWERED_TRIES = 3
# The newest refusal codes kept for a test or a log to read: in a long aamio serve the list grew for as long as it ran.
REFUSALS_KEPT = 1000
# Refusals said once for each partner, session and code; the set is emptied when it reaches this, so a line may come again.
SAID_KEPT = 1024
# What was turned away before a sender was known is said at most this often, in seconds: anyone in range can send it.
UNVERIFIED_SAID_EVERY = 60
KIND_NAMES = {carry.MESSAGE: "a message", carry.RECEIPT: "a receipt", carry.ASK: "an ask", carry.CHALLENGE: "a challenge",
              carry.OPEN: "an open", carry.CLOSE: "a close"}


class Carrier:
    def __init__(self, state, process, profile, known, clock=time.monotonic, wall=time.time, log=None,
                 retry_seconds=2.0, ask_retry_seconds=5.0, tries=carry_state.TRIES_DEFAULT, note=None,
                 addresses=None, heard=None, name_of=None, on_here=None, attention=None):
        self.state, self.process, self.profile, self.known = state, process, profile, list(known)
        # Told where a partner was heard from, fresh, so the home can keep it; told where the transport says it is reached.
        self.heard = heard or (lambda pk, address: None)
        self.on_here = on_here or (lambda here: None)
        # A partner as the user knows it, for the line that says a message came in.
        self.name_of = name_of or (lambda pk: pk.hex()[:8])
        # One profile for every partner, or a function from a partner's key to its own (B5).
        self.profile_of = profile if callable(profile) else (lambda pk: profile)
        self.clock, self.wall = clock, wall
        self.random = random.Random()
        self.log = log or (lambda line: None)
        self.log_sender_hints = False
        self.last_unverified_hint = None
        # What the user is to hear, as a message that is not sent again: where the runtime keeps attention, or the log.
        self.note = note or self.log
        # What the user is to hear once, with a state of its own, as a message refused in a session that has expired.
        self.attention = attention or (lambda state, text: self.log("transport %s: %s" % (self.process.name, text)))
        self.retry_seconds, self.ask_retry_seconds, self.tries = retry_seconds, ask_retry_seconds, tries
        rate_down = process.properties.get("rate_down")
        frame_down = process.properties.get("max_frame_down")
        slow = isinstance(rate_down, (int, float)) and not isinstance(rate_down, bool) and rate_down > 0 and isinstance(frame_down, int)
        # A partner sends a message again whole one turn after a try began, and what one try lacks is filled in from the
        # next: frames are held while it has three of its longest turns, its turn as _turn works it out, the random part
        # at the top, from the frames and the rate of what comes in here (the field test of 9 December 2026, finding 2).
        seconds_down = frame_down / rate_down if slow else 0.0
        answer_down = -(-ANSWER_BYTES // max(1, frame_down - carry.FRAME_HEADER)) if slow else 0
        self.reassembly = Reassembly(clock, frame_seconds=seconds_down,
                                     turn=lambda count: SLACK * seconds_down * (count + answer_down) * (1 + JITTER))
        self.frame_limit = process.properties["max_frame_up"]
        # A full frame's time on the medium, as the transport's rate says, and what the waits are measured in where the
        # medium is slow. Over sound a frame is 16 seconds: a try every 2 seconds filled the air with copies of a
        # message whose receipt then had no turn, and a session could not be opened in the 30 seconds a send waited.
        rate = process.properties.get("rate_up")
        self.frame_seconds = self.frame_limit / rate if isinstance(rate, (int, float)) and not isinstance(rate, bool) and rate > 0 else 0.0
        self.queue = []          # [frames, to, mark or None, ids given so far], in order
        self.given = {}          # mark -> the frame ids of each try that was given to the transport whole
        self.handed = set()      # marks one try of which the transport said it handed over whole (B6 1)
        self.messages = {}       # mark -> {"envelope", "pair", "next"}: sent, and its receipt not come
        self.control = {}        # id -> {"envelope", "to", "pair", "kind", "next", "tries", "most"}: challenges and opens
        self.asks = {}           # (partner pk, session) -> {"next", "tries"}
        self.answered = {}       # (partner pk, session) this party may send in -> when its challenge came, in that order
        # (partner pk, session) of this party's own that the partner answered before it asked for a new session of its own
        # while the last it opened was young: taken as a restart there, so no new message goes in them (A7.2).
        self.stale = set()
        self.ended_said = set()  # (partner pk, session, kind, counter) of receipts of kind 3 and 4 said to the user
        self.ended = {}          # mark -> why a receipt of kind 3 or 4 ended it in this process, for the answer of a send
        # partner pk -> the transport address it was last heard from fresh, or the home kept from before
        self.addresses = dict(addresses or {})
        self.refused = []        # the newest codes, for a test or a log to read
        self.refusals_said = set()  # (partner pk, session, code) of refusals said once
        self.refusals_answered = set()  # those of them a receipt of kind 3 or 4 went back for (A7.1)
        self.unverified = {}        # code -> how many were turned away before a sender was known, not said yet
        self.unverified_said_at = None
        self.budget, self.budget_at = UNVERIFIED_PER_SECOND, clock()
        self.counter = 0
        known_set = set(self.known)
        for key, pk, session, _counter, envelope in state.unconfirmed():
            # A message in a session without a challenge went as a file (aamio carry export) and waits for the receipt
            # that comes back the same way. Taken up here it went over the transport as well, where the partner's
            # profile has a challenge: refused, and its receipt of kind 4 ended it as unknown while the file was still
            # on its way (aamio carry export, 16 December 2026).
            if state.one_way_deadline(key) is not None:
                continue
            # Sent before this process started: taken up with the same bytes and the tries that are left, when they
            # were written as the partner's profile says now (B5).
            if pk in known_set and self._fits_profile(key, pk, envelope):
                self.messages[key] = {"envelope": envelope, "pair": (pk, session), "next": clock()}

    # ---------------------------------------------------------- out

    def _fits_profile(self, key, pk, envelope):
        """Whether bytes written earlier may go on under the partner's profile now, given up and said when they may not.

        Readable bytes taken up after the partner's profile became sealed went out readable (the follow-up check of 15
        November 2026). A message is never sealed again under its mark, so it is given up: its mark and hash stay for a
        late receipt, and its outcome is unknown, since an earlier try may have arrived.
        """
        mode = carry.SEALED if self.profile_of(pk)["mode"] == "sealed" else carry.READABLE
        if envelope[4] == mode:
            return True
        self.state.give_up(key)
        self.note("%s was written %s, and the profile for that partner is %s now, so it is not sent again: B5 sends no message under another mode. "
                  "Its outcome is unknown, since an earlier try may have arrived; send it again as a new message to have it go %s."
                  % (key, "readable" if envelope[4] == carry.READABLE else "sealed", self.profile_of(pk)["mode"], self.profile_of(pk)["mode"]))
        return False

    def _queued(self, key):
        """Do not spend a limited attempt while some of its frames still await credit."""
        return any(item[2] == key and (not item[3] or item[5] is not None) for item in self.queue)

    def _frames(self, size):
        """How many frames size bytes take on this medium."""
        return -(-size // max(1, self.frame_limit - carry.FRAME_HEADER))

    def _turn(self, envelope, base):
        """How long to wait for the answer to an envelope before it goes again: base, or on a slow medium the time the
        envelope and what answers it take there, with slack. A fast medium never reaches base."""
        slow = SLACK * self.frame_seconds * (self._frames(len(envelope)) + self._frames(ANSWER_BYTES))
        return base if slow <= base else slow * (1 + JITTER * self.random.random())

    def handshake_seconds(self):
        """What a challenge and its open take on this medium, with slack: what a profile's challenge window has to give."""
        return SLACK * self.frame_seconds * 2 * self._frames(ANSWER_BYTES)

    def airtime_of_handshake(self):
        """A challenge's and its open's time on this medium, at most: every frame counted as a full one."""
        return 2 * self._airtime(ANSWER_BYTES)

    def window_for_opens(self, tries=3):
        """A challenge window in which an open has tries chances to come through on this medium, the longest turns
        counted: what a profile for a slow medium is to give. A lost open loses its session."""
        turn = SLACK * self.frame_seconds * 2 * self._frames(ANSWER_BYTES) * (1 + JITTER)
        return 2 * self._airtime(ANSWER_BYTES) + (tries - 1) * turn

    def patience(self, size):
        """How long a send of size bytes of content takes on this medium when nothing is lost: an ask, its challenge and
        the open, the message and its receipt, with slack. Next to nothing on a fast medium."""
        return SLACK * self.frame_seconds * (4 * self._frames(ANSWER_BYTES) + self._frames(size + MESSAGE_BYTES))

    def bare(self, size):
        """The time an envelope of size bytes takes on this medium at the rate the transport gave, its frames' headers
        counted and nothing else: no ask, no answer, no wait for a turn, and no frame sent again. Nothing on a fast
        medium. patience is how long a send waits, with slack; over LoRa a file took a quarter to a half of it (the
        field round of 10 December 2026), so the least a message takes is told apart from it here."""
        return self.frame_seconds * (size + carry.FRAME_HEADER * self._frames(size)) / self.frame_limit

    def _queue(self, envelope, to, key=None, counted=True, cutoff=None):
        """An envelope in frames, waiting for room. counted says whether the try it is has been counted in the state:
        the first try of a message is, when the message is written, and a later one is counted as it begins."""
        self.queue.append([carry.split(envelope, self.frame_limit), to, key, [], counted, cutoff])

    def _control(self, envelope, to, kind, pair, most, window):
        """A challenge or an open, sent again with the same bytes one turn after it went, as long as it can still arrive
        in the challenge window: a try that began later would come after the window, and be turned down, so it is left out.

        An open goes again on the same turn as a challenge, though the first receipt in its session is what shows it came:
        waiting for the message behind it and that message's receipt as well, an open over sound had two tries within a
        window of 60 seconds at eight times real time, and when both were lost, so was the session (16 November 2026).
        """
        now = self.clock()
        self.counter += 1
        self.control["c-%d" % self.counter] = {"envelope": envelope, "to": to, "pair": pair, "kind": kind,
                                               "next": now + self._turn(envelope, self.retry_seconds), "tries": 1, "most": most,
                                               "until": now + window - self._airtime(ANSWER_BYTES)}
        self._queue(envelope, to)

    def _airtime(self, size):
        """The bare time size bytes take on the medium, as the transport's rate says; nothing on a fast medium."""
        return self.frame_seconds * self._frames(size)

    def open(self, partner_pk):
        """Ask the partner for a session of this party's: the challenge and the open follow in pump."""
        session, envelope = self.state.ask(partner_pk, self.profile_of(partner_pk), self.clock())
        self.asks[(partner_pk, session)] = {"next": self.clock() + self._turn(envelope, self.ask_retry_seconds), "tries": 1}
        self._queue(envelope, self.addresses.get(partner_pk))
        return session

    def asking(self, partner_pk):
        """Whether an ask for a session with the partner is under way: sent, and gone again on its own until answered."""
        return any(pk == partner_pk for pk, _session in self.asks)

    def is_open(self, partner_pk, session):
        return (partner_pk, session) in self.answered

    def open_session(self, partner_pk):
        """The newest session of this party's with the partner that a challenge has answered, or None."""
        found = None
        for pk, session in self.answered:
            if pk == partner_pk:
                found = session
        return found

    def usable_session(self, partner_pk, seconds):
        """The newest session of this party's with the partner whose challenge came less than seconds ago, or None. None
        too when a message in it went UNANSWERED_TRIES tries without a receipt and nothing later in it was confirmed (A7):
        the next message asks for a new session. Never one that is closed, by a close or by a receipt of kind 3 or 4
        (A7.1), nor one the partner answered before it asked for a new session while its last was young (A7.2)."""
        found, now = None, self.clock()
        for (pk, session), at in self.answered.items():
            if pk == partner_pk and now - at < seconds:
                found = session
        # Only the newest is a candidate: where it is closed or taken as lost at a restart, the older ones are too.
        if found is None or (partner_pk, found) in self.stale or not self.state.sendable(partner_pk, found):
            return None
        if self.state.unanswered(partner_pk, found, UNANSWERED_TRIES):
            return None
        return found

    def ask_due(self, partner_pk):
        """Seconds until the answer to the ask under way with the partner is due on this medium, or None without one."""
        due = [entry["next"] for (pk, _session), entry in self.asks.items() if pk == partner_pk]
        return None if not due else max(0.0, min(due) - self.clock())

    def send(self, partner_pk, session, content, deadline=0, *, local_send_until=None):
        """A message in an open session, sent again with the same bytes until its receipt comes: its mark."""
        cutoff = None
        if local_send_until is not None:
            if type(local_send_until) is not int or not 1 <= local_send_until <= 0xffffffff:
                raise ValueError("local_send_until must be a positive UTC second up to 2^32-1")
            mono, wall = self.clock(), self.wall()
            if wall >= local_send_until + 1:
                raise CarryRefused("carry_local_expired", "the local send window closed before queueing")
            cutoff = (local_send_until + 1, mono + (local_send_until + 1 - wall))
        # Existing state format. The reservation consumes its sole try atomically
        # before queueing. No owner after a crash can send these bytes again.
        envelope = self.state.send(partner_pk, session, content, self.profile_of(partner_pk),
                                   deadline=deadline, most=1 if cutoff else self.tries)
        key = carry_state.mark(partner_pk, session, self.state.counter_of(partner_pk, session))
        self.messages[key] = {"envelope": envelope, "pair": (partner_pk, session), "next": self.clock() + self._turn(envelope, self.retry_seconds)}
        self._queue(envelope, self.addresses.get(partner_pk), key, cutoff=cutoff)
        return key

    def confirmed(self, key):
        """True only when the receipt came; never for a message whose tries ran out without one."""
        return self.state.outcome(key) == "confirmed"

    def outcome(self, key):
        """waiting while it is sent again, confirmed when its receipt came, and unknown when the tries ran out
        without one (it may still have arrived) or nothing is known of it."""
        return self.state.outcome(key)

    def handed_over(self, key):
        """B6 1: the transport said sent for every frame of one try at the message, in this process. Nothing about receipt."""
        if key in self.handed:
            return True
        for ids in self.given.get(key, []):
            if ids and all(self.process.status(frame_id) == "sent" for frame_id in ids):
                self.handed.add(key)
                self.given.pop(key, None)
                return True
        return False

    # ---------------------------------------------------------- what came in

    @property
    def inbox(self):
        """What came and is kept that the program has not taken: (sender pk, session, counter, content, mark), in order."""
        return [(pk, session, counter, content, key) for key, pk, session, counter, content in self.state.pending()]

    def take(self, key):
        """The program has the message: the state keeps only its mark from now on."""
        self.state.handed_over(key)

    # ---------------------------------------------------------- in and out

    def pump(self, timeout=0.05):
        """Read what the transport said, deliver what is whole, resend what waits, and give frames within the room."""
        for event in self.process.poll(timeout=timeout):
            if event[0] == "received":
                self._received(event[1], event[2])
            elif event[0] == "status":
                # A status report is not the service's startup line. That line requires a fresh ready.
                state = "reported up" if event[1] == "up" else event[1]
                reason = "" if event[2] is None else " %s" % event[2]
                self.log("transport %s: %s%s" % (self.process.name, state, reason))
            elif event[0] == "here":
                self.on_here(event[1])
        self._say_unverified()
        self._resend()
        self._flush()
        self.process.check_time()

    def _received(self, source, frame):
        try:
            envelope = self.reassembly.add(frame)
        except CarryRefused as refused:
            self._refused(refused.code)
            return
        if envelope is None:
            return
        now = self.clock()
        self.budget = min(UNVERIFIED_PER_SECOND, self.budget + (now - self.budget_at) * UNVERIFIED_PER_SECOND)
        self.budget_at = now
        if self.budget < 1:
            self._refused("unverified_over_budget")
            return
        self.budget -= 1
        try:
            result, reply, got = self.state.deliver(envelope, self.known, self.profile_of, now, int(self.wall()))
        except CarryRefused as refused:
            # A refusal stays here (A7): said where the user sees it and counted. Two are answered over the medium, a
            # session not known with a receipt of kind 4 and one expired for good with a receipt of kind 3 (A7.1): they go
            # back where the refused frames came from, as every receipt does, each sealed to its own partner.
            for _pk, answer in refused.answers:
                self._queue(answer, source)
            if self.log_sender_hints and refused.code == "carry_unknown_sender":
                self.last_unverified_hint = refused.unverified_hint
            self._refused(refused.code, refused.reading, answered=bool(refused.answers))
            return
        if source is not None and result == "accepted" and got.kind in (carry.CHALLENGE, carry.OPEN, carry.MESSAGE):
            # Fresh: a challenge answers an ask of ours, an open a challenge of ours, and a new message has a counter
            # never taken before. The address it came from is where the partner is now.
            if self.addresses.get(got.sender) != source:
                self.addresses[got.sender] = source
                self.heard(got.sender, source)
        pair = (got.sender, got.session)
        if got.kind == carry.CHALLENGE:
            # A session with the partner is open: every ask to it ends, the one this answers and any made since. Asked
            # again on a slow medium, each took turns from the messages it was asked for.
            for asked in [key for key in self.asks if key[0] == got.sender]:
                del self.asks[asked]
            self.answered.setdefault(pair, now)
            # The open is sent again with the same bytes through the challenge window, until the
            # first receipt in the session shows it came: on a medium that loses frames, one try is not enough.
            # The window was counted from before the challenge went, so the challenge's own time on the medium is off it.
            window = self.profile_of(got.sender)["challenge_window"]
            self._control(reply, source, "open", pair, self._window_tries(got.sender), window - self._airtime(ANSWER_BYTES))
            return
        if got.kind == carry.OPEN:
            # A session the partner asked for is open: every challenge to it ends, the one this answers and any made since,
            # as a challenge ends every ask (above). A device that asked twice, the first answer being slow, opened its
            # session with the first challenge, and the second went again every two seconds through the whole window of
            # 480 seconds, taking the turns of receipts and answers on a slow line (finding 10 of the field report of
            # 25 November 2026). A copy of an open never comes this far: it is refused as carry_nonce_used.
            self._opened(got.sender)
            return
        if got.kind == carry.RECEIPT:
            key = carry_state.mark(got.sender, got.content[1:9], int.from_bytes(got.content[9:13], "big"))
            self.messages.pop(key, None)
            self._settled(pair, "open")
            if got.content[0] in (carry.NOT_STORED, carry.SESSION_UNKNOWN):
                self._ended(pair, key, got.content[0])
            return
        if got.kind == carry.ASK:
            self._young_ask(got.sender, now)
            # The challenge too is sent again with the same bytes until its open comes, or the window is gone; a try is
            # left out when the challenge and its open could no longer come through within it.
            window = self.profile_of(got.sender)["challenge_window"]
            self._control(reply, source, "challenge", pair, self._window_tries(got.sender), window - self._airtime(ANSWER_BYTES))
            return
        # A message: its receipt goes back. A bound one may have opened its session itself, its open lost (A6.2 point 6),
        # and then no challenge to the partner goes again, as after an open. One in a session that was open before ends
        # nothing: a challenge asked for since may still be needed.
        if self._pending(pair, "challenge"):
            self._opened(got.sender)
        if reply is not None:
            self._queue(reply, source)
        if result == "accepted" and got.kind == carry.MESSAGE:
            # Said where the owner keeps its log, as aamio serve's window: it said nothing when a message came, and a
            # test between two machines had nothing to look at until the read (19 November 2026).
            self.log("transport %s: a message came in from %s" % (self.process.name, self.name_of(got.sender)))

    def _window_tries(self, pk):
        # A challenge goes again one turn after it went, a turn being as long as a challenge and its open take.
        return max(1, int(self.profile_of(pk)["challenge_window"] / max(self.retry_seconds, SLACK * self.frame_seconds * 2 * self._frames(ANSWER_BYTES))))

    def _refused(self, code, reading=None, answered=False):
        """A refusal, kept here, and said where the user sees it, as A7 asks. answered says that a receipt of kind 3 or 4
        was queued to go back for it (A7.1).

        Once the sender was verified, it is said once for each partner, session
        and code: a message in a session that has expired, as each session with
        a challenge has after aamio starts again (A6.8), goes to attention, since
        it was not stored and has to be sent again, and anything else to the log.
        What was turned away before a sender was known is counted and said at
        most once a minute, since anyone in range can send it. Until 22 November
        2026 every refusal went into a list that only tests read.
        """
        self.refused.append(code)
        del self.refused[:-REFUSALS_KEPT]
        if reading is None:
            counted = code + (", answered with a receipt of kind 4" if answered else "")
            self.unverified[counted] = self.unverified.get(counted, 0) + 1
            self._say_unverified()
            return
        said = (reading.sender, reading.session, code)
        if said in self.refusals_said:
            return
        if len(self.refusals_said) >= SAID_KEPT:
            self.refusals_said.clear()
            self.refusals_answered.clear()
        self.refusals_said.add(said)
        if answered:
            self.refusals_answered.add(said)
        who = self.name_of(reading.sender)
        if code == "carry_session_expired" and answered:
            self.attention("session_expired", "a message from %s came in a session this aamio can no longer take messages in, and was refused, so it "
                                              "was not stored: the session was opened before this aamio started again, when its age can no longer be "
                                              "measured, or it has outlived its lifetime (contract 3, A6.8). A receipt saying so is queued to go back (A7.1): "
                                              "%s's aamio takes a new session when it reads it, or, if it is from before 28 November 2026, after three "
                                              "tries without a receipt, and what it sent in the old session has to be sent again from there." % (who, who))
            return
        if code == "carry_session_expired":
            self.attention("session_expired", "a message from %s came in a session this aamio takes no messages in now, and was refused, so it was "
                                              "not stored: the profile for %s gives a session a shorter lifetime now than this one was opened with "
                                              "(contract 3, A6.6). Nothing went back, since with the profile set back the same bytes are taken; %s's "
                                              "aamio takes a new session after three tries without a receipt (A7)." % (who, who, who))
            return
        self.log("transport %s: %s from %s was refused with %s, and %s (contract 3, A7.1)"
                 % (self.process.name, KIND_NAMES.get(reading.kind, "an envelope"), who, code,
                    "a receipt saying so is queued to go back" if answered else "nothing went back over the medium"))

    def refusals_from(self, partner_pk):
        """What this process turned away of what a partner sent, once its sender was verified: (session, code, whether a
        receipt of kind 3 or 4 went back for it), each once, in no order. For a program that waits for the partner's
        message and would otherwise hear nothing: the user is told in attention, which such a program does not read."""
        return [(session, code, (pk, session, code) in self.refusals_answered)
                for pk, session, code in self.refusals_said if pk == partner_pk]

    def _end(self, key, why):
        """Why a message is over before its receipt, for the answer a send gives while this process lives (ended_by)."""
        if len(self.ended) >= SAID_KEPT:
            self.ended.pop(next(iter(self.ended)))
        self.ended[key] = why

    def ended_by(self, key):
        """not_stored, session_unknown or session_unknown_other when a receipt of kind 3 or 4 ended the message in this
        process, else None: kind 3 for it, kind 4 for it, or kind 4 for another message in its session (A7.1)."""
        return self.ended.get(key)

    def _ended(self, pair, key, kind):
        """A receipt of kind 3 or 4 the state took (A7.1): this party's own session is closed, and what waited in it is
        over by the kind, so none of it goes again. The user hears it once, since it is signed and no guess.

        The session stays among those answered, closed: the newest decides what the next message uses, and taken out, a
        session answered before it, as young, was chosen instead (the review of 28 November 2026)."""
        pk, _session = pair
        over = [other for other, entry in self.messages.items() if entry["pair"] == pair and self.state.outcome(other) != "waiting"]
        for other in over:
            # A try of it still queued is dropped in _flush, as for a message whose receipt came.
            del self.messages[other]
            self._end(other, "session_unknown_other")
        # A message confirmed before keeps its receipt: a late kind 3 or 4 for it ends the session, not the message.
        confirmed = self.state.outcome(key) == "confirmed"
        if not confirmed:
            self._end(key, "not_stored" if kind == carry.NOT_STORED else "session_unknown")
        said = (pk, pair[1], kind, key if kind == carry.NOT_STORED else None)
        if said in self.ended_said:
            return
        if len(self.ended_said) >= SAID_KEPT:
            self.ended_said.clear()
        self.ended_said.add(said)
        who = self.name_of(pk)
        if kind == carry.NOT_STORED and not confirmed:
            self.note("%s did not store %s: the session it went in had expired there, as after %s's aamio started again or past its "
                      "lifetime, so it never will (contract 3, A7.1). It is not sent again, and its outcome stays unknown in the outbox: "
                      "send it again as a new message. The next message to %s asks for a new session." % (who, key, who, who))
            return
        others = len(over)  # the receipt's own message left self.messages as the receipt was taken
        if confirmed:
            ending = "The message %s was confirmed before and stays confirmed." % key
        else:
            ending = "The message %s is not sent again, and its outcome is unknown, since it may have arrived before %s lost the session." % (key, who)
        if others:
            ending += " %d other message%s that waited in the session %s not sent again either, and %s outcome is unknown." % (
                others, "" if others == 1 else "s", "is" if others == 1 else "are", "its" if others == 1 else "their")
        if kind == carry.NOT_STORED:
            self.note("%s closed the session %s went in: it has expired there (contract 3, A7.1). %s The next message to %s asks for a new "
                      "session." % (who, key, ending, who))
            return
        self.note("%s did not know the session %s went in: it may have started again and forgotten it (contract 3, A7.1). %s The next "
                  "message to %s asks for a new session." % (who, key, ending, who))

    def _young_ask(self, pk, now):
        """An ask from a partner whose newest session with this party is young: taken as a restart there, so no message of
        this party's goes in a session of its own the partner answered before (A7.2). A guess, so it goes to the log."""
        age = self.state.young(pk, now, self.profile_of(pk))
        if age is None:
            return
        before = [pair for pair in self.answered if pair[0] == pk and pair not in self.stale]
        if not before:
            return
        self.stale.update(before)
        self.log("transport %s: %s asked for a new session %d s after opening one: taken as a restart, the next message to it goes in a new session"
                 % (self.process.name, self.name_of(pk), int(age)))

    def _say_unverified(self):
        """What was turned away before a sender was known, counted by code, said at most once a minute (_refused)."""
        if not self.unverified:
            return
        now = self.clock()
        if self.unverified_said_at is not None and now - self.unverified_said_at < UNVERIFIED_SAID_EVERY:
            return
        self.unverified_said_at = now
        counted = ", ".join("%s %d" % item for item in sorted(self.unverified.items()))
        self.unverified = {}
        if self.last_unverified_hint is not None:
            counted += " (last unverified sender hint %s)" % self.last_unverified_hint
            self.last_unverified_hint = None
        self.log("transport %s: turned away before a sender was known, said at most once a minute: %s" % (self.process.name, counted))

    def _settled(self, pair, kind):
        for key, entry in list(self.control.items()):
            if entry["pair"] == pair and entry["kind"] == kind:
                del self.control[key]

    def _pending(self, pair, kind):
        return any(entry["pair"] == pair and entry["kind"] == kind for entry in self.control.values())

    def _opened(self, partner_pk):
        """The partner has opened a session it asked for: no challenge to it goes again, for that session or another."""
        for key, entry in list(self.control.items()):
            if entry["pair"][0] == partner_pk and entry["kind"] == "challenge":
                del self.control[key]

    def _resend(self):
        now = self.clock()
        for key, entry in list(self.messages.items()):
            if now < entry["next"]:
                continue
            if self._queued(key):
                # The last try still waits for room: a try is counted when it can be given to the transport, not while
                # copies pile up behind one that has not gone.
                entry["next"] = now + self.retry_seconds
                continue
            if not self._fits_profile(key, entry["pair"][0], entry["envelope"]):
                del self.messages[key]
                continue
            if not self.state.tries_left(key):
                # The tries are used: the bytes go, and the outcome is unknown for good (A7).
                self.state.tried(key)
                self.log("no receipt for %s, and its tries are used" % key)
                del self.messages[key]
                continue
            entry["next"] = now + self._turn(entry["envelope"], self.retry_seconds)
            # Queued, the try has used nothing: it is counted as it begins, in _flush, when it can be given to the
            # transport. Counted here, every new owner used a try as it took the outbox up, room or not, and a
            # budget went with nothing sent (the check of 16 November 2026).
            self._queue(entry["envelope"], self.addresses.get(entry["pair"][0]), key, counted=False)
        for key, entry in list(self.control.items()):
            if now < entry["next"]:
                continue
            if entry["tries"] >= entry["most"] or now > entry["until"]:
                del self.control[key]
                continue
            entry["tries"] += 1
            entry["next"] = now + self._turn(entry["envelope"], self.retry_seconds)
            # Back where what it answers came from: a challenge to where the ask came from, an open to where the
            # challenge did. An ask moves no address (see above), so the address known may be another machine's.
            self._queue(entry["envelope"], entry["to"] if entry["to"] is not None else self.addresses.get(entry["pair"][0]))
        for (pk, session), entry in list(self.asks.items()):
            if now < entry["next"]:
                continue
            del self.asks[(pk, session)]
            if entry["tries"] < self.tries:
                new_session, envelope = self.state.ask(pk, self.profile_of(pk), now)
                tries = entry["tries"] + 1
                self.asks[(pk, new_session)] = {"next": now + self._turn(envelope, self.ask_retry_seconds), "tries": tries}
                # A known address that has stopped answering, as a machine with a Bluetooth address of another day, is
                # not asked for good: every second ask goes to nobody in particular, as AAMIO_BT_PEERS or a broadcast.
                self._queue(envelope, self.addresses.get(pk) if tries % 2 == 1 else None)

    def _drop_if_expired(self, key, cutoff, index=0):
        if self.wall() < cutoff[0] and self.clock() < cutoff[1]:
            return False
        self.state.give_up(key)
        self.messages.pop(key, None)
        self.queue.pop(index)
        return True

    def _flush(self):
        while self.queue:
            frames, to, key, ids, counted, cutoff = self.queue[0]
            if self.process.room() <= 0:
                break
            if key is not None and not ids:
                # A try at a message begins here, so here is where it may still be stopped: when the message is over
                # (its receipt came, or its tries are used), or when the partner's profile is of another mode now than
                # the bytes were written under. Queued earlier, it went out all the same once there was room.
                entry = self.messages.get(key)
                if entry is None or not self._fits_profile(key, entry["pair"][0], entry["envelope"]):
                    self.messages.pop(key, None)
                    self.queue.pop(0)
                    continue
                if not counted:
                    # Counted in the state before its first frame goes, so a restart never gives back a try that
                    # was used, and counted only now that there is room for it.
                    if not self.state.tried(key):
                        self.log("no receipt for %s, and its tries are used" % key)
                        self.messages.pop(key, None)
                        self.queue.pop(0)
                        continue
                    self.queue[0][4] = True
                # The next try is one turn after this one began, however long it waited for room.
                entry["next"] = self.clock() + self._turn(entry["envelope"], self.retry_seconds)
            # Check again for each frame, including a partially sent message.
            if cutoff and self._drop_if_expired(key, cutoff):
                continue
            frame = frames.pop(0)
            frame_id = self.process.send(frame, to=to)
            if frame_id is None:
                frames.insert(0, frame)
                break
            ids.append(frame_id)
            if not frames:
                self.queue.pop(0)
                if key is not None and key not in self.handed:
                    self.given.setdefault(key, []).append(ids)
                # The final frame can wait longer for credit than a whole turn.
                # Allow time for the answer once the entire single attempt is out.
                if cutoff and key in self.messages:
                    entry = self.messages[key]
                    entry["next"] = self.clock() + self._turn(entry["envelope"], self.retry_seconds)
        # A busy medium may have an ordinary message in front of an expiring one.
        # Retire all observed expiries even without credit, including a send that returned None.
        for index in range(len(self.queue) - 1, -1, -1):
            _, _, key, _, _, cutoff = self.queue[index]
            if cutoff:
                self._drop_if_expired(key, cutoff, index)
        # The host measures how long frames wait for room (B3.2), so it is told whether any do.
        self.process.waiting_for_room(bool(self.queue))

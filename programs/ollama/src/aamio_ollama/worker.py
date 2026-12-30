"""The model partner's loop: what comes is read, the model answers, the answer goes back, and jobs.py keeps account.

One loop owns the home, queue, quotas and sends. By default it also calls the model synchronously.
With model_parallel above one, only model calls run concurrently. The loop saves completed answers
as they arrive, without waiting for an earlier question from a different request.

The home is the worker's own. It holds it for as long as it runs, and reads every message that comes to it: what is
not a question it may answer is counted and dropped, never answered.

In the open mode there is a second way in, the door (door.py), for keys nobody listed. What comes there never passes
through the home: it is checked here, counted against the day's quotas, put in the same queue, and answered from here to
the address the question named. A partner's question and answer go as before.
"""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as wait_for_model
from contextlib import nullcontext
from dataclasses import replace
import json
import os
import sqlite3
import time

from aamio import transports
from aamio.client import AamioClient
from aamio.crypto import hash_prefix, is_key, unb64url
from aamio.errors import code_of
from aamio.runtime import Runtime, SendFailed

from . import faq, knowledge, ledger, model, protocol
from .door import Door, board_for
from .jobs import BUSY, Jobs
from .routing import Router, _check_guard

FOLLOW_EVERY = 5          # seconds between looks at the outbox for answers a transport still carries
PRUNE_EVERY = 600         # seconds between prunes of rows that are done
MODEL_RETRY = 15          # seconds before a question the model failed on is tried again, while tries are left
NOT_SENT_RETRY = 30       # seconds before an answer that could not go out at all is tried again
NOT_SENT_GIVE_UP = 7200   # seconds after the question came when an answer that never went is given up
FAILED_TURN_PAUSE = 5     # seconds after a turn that failed in a way nothing here foresaw
# What a body takes beside the answer's text, measured with the longest values re and seen can have; and a little more.
ROOM_MARGIN = 32
# The HTTPS service accepts 65,536 bytes AFTER sealing. 48,000 bytes of
# plaintext expand to 64,000 in base64, leaving room for the box and envelope.
SERVICE_BODY_BYTES = 48_000
ENDINGS = ("not_stored", "session_unknown", "session_unknown_other")
# Keep the delivery rule even after a restart with another FAQ or model_info setting.
FAQ_SOURCES = ("fixed", "faq", "faq_missing")
GREET_GAP = 300           # seconds before a key that poked is greeted again: the address it got is good for longer
GREET_TRIES = 3           # tries at a greeting that is known not to have gone, NOT_SENT_RETRY apart
GREETINGS_A_TURN = 5      # greetings sent in one turn at most, so that a crowd of pokes does not hold the model up

TAKEN = {
    "new": "queued for the model",
    "retry": "queued for the model again after an explicit retry of an unavailable model",
    "same": "asked again while it is being answered; nothing more to do",
    "resend": "asked again, and the answer made already goes again",
    "resend_later": "asked again soon after the answer went; it goes again when resend_gap has passed",
    "conflict": "the same id with another question: the first question stands, this one is counted and not answered",
    "full": "the queue is full; not taken, and the asker can ask again",
    "peer_full": "this partner has as many questions waiting as it may; not taken, and it can ask again",
    "quota_key": "this key has asked as many as one key may in a day; not taken",
    "quota_total": "as many as this partner answers in a day have been asked; not taken",
}


def storage_failed(error):
    """Whether an error says the queue could not be read or written, as with a full disk or a file another holds.

    Then the next try may go well, and nothing is given up for it. sqlite3 says such things with OperationalError, and
    a file that is no longer a database with DatabaseError itself. Its other errors are about what was to be written.
    """
    return isinstance(error, sqlite3.OperationalError) or type(error) is sqlite3.DatabaseError


def seq_of(thing):
    """The number the service gave a message or a post, or 0 when it has none that can be read."""
    try:
        return int(thing.get("seq") or 0)
    except (AttributeError, TypeError, ValueError, OverflowError):
        return 0


def where_of(error):
    """Where in the code an error was raised, as a file and a line: enough to find it by. An error's own words are
    not said, since they may quote what a stranger sent, and the log names no question."""
    trace = error.__traceback__
    while trace is not None and trace.tb_next is not None:
        trace = trace.tb_next
    if trace is None:
        return "nowhere known"
    return "%s line %d" % (os.path.basename(trace.tb_frame.f_code.co_filename), trace.tb_lineno)


def ended_of(sent):
    """Why a send over a transport ended before its receipt: not_stored, session_unknown, session_unknown_other or None.

    aamio 0.7.4 says it only in the send's note, which it makes from Runtime.CARRIED_NOTES under the reason as key. A
    note equal to the one made under a reason for the same transport is that reason, in whatever words the installed
    aamio uses. A later aamio that gives the reason as a field of its own is taken at its word.
    """
    said = sent.get("ended")
    if said in ENDINGS:
        return said
    notes = getattr(Runtime, "CARRIED_NOTES", None)
    if sent.get("status") != "unknown" or not isinstance(notes, dict):
        return None
    for why in ENDINGS:
        template = notes.get(why)
        try:
            if isinstance(template, str) and sent.get("note") == template % {"via": sent.get("via"), "wait": 0}:
                return why
        except (KeyError, TypeError, ValueError):
            continue
    return None


class Worker:
    def __init__(self, config, runtime_factory=None, chat=None, clock=time.time, log=None, door_factory=None,
                 model_guard=None):
        # A failed chat might already have reached a selected model. Never replay
        # routed jobs automatically, including recovery of interrupted generations.
        if config.router and config.router.enabled and config.model_tries != 1:
            config = replace(config, model_tries=1)
        self.config = config
        self.allowed = frozenset(config.allowed_keys)
        self.people = ledger.customers(config) if config.metering else {}
        self.runtime_factory = runtime_factory or self._runtime
        self.door_factory = door_factory or self._door
        self.door = None
        self.chat = chat or model.chat
        self.router = Router(config, guard=model_guard) if config.router and config.router.enabled else None
        self.clock = clock
        self.log = log or (lambda line: None)
        self.model_guard = model_guard
        self.refresher = None
        self.rt = None
        self.jobs = None
        self.followed_at = 0.0
        self.pruned_at = 0.0
        self._said = {}
        # What came through the door and is not taken yet, after a turn that failed with it in hand: taken first at the next.
        self.held = []
        # A turn has failed, and what it left half done is not picked up yet.
        self.stumbled = False
        self._pool = None
        self._pending = {}

    # ------------------------------------------------------------------ opening and closing

    def _runtime(self):
        rt = Runtime(home=self.config.home, host=self.config.host, log=self._aamio_said)
        # A single unverified hint alongside the rate-limited refusal count helps
        # an operator compare the terminal's key. Older cores only log counts.
        if self.config.allowed_keys:
            service = rt.transport_service()
            if service is not None:
                service.log_sender_hints = True
        return rt

    def _door(self, rt):
        """The door of the open mode. It reads with clients of its own, one for each call it holds at the service."""
        board, problem = board_for(self.config, rt.client.host) if self.config.poke else (rt.client.board, None)
        if problem is not None:
            raise ValueError(problem)
        return Door(self.config, rt.keys, self.jobs, lambda: AamioClient(rt.client.host, board=board), clock=self.clock, log=self.log)

    def _aamio_said(self, line):
        """What the runtime says, once a minute at most for the same words: without its inbox it says so every 2 s."""
        now = time.monotonic()
        last = self._said.get(line)
        if last is not None and now - last < 60:
            return
        if len(self._said) > 200:
            self._said.clear()
        self._said[line] = now
        self.log("aamio: %s" % line)

    def open(self):
        try:
            # Only the owner may recover work. A competing start must leave the live queue alone.
            self.rt = self.runtime_factory()
            self.jobs = Jobs(self.config.jobs_path, self.clock, on_unpaid=ledger.unpaid if self.config.metering else None)
            if self.config.metering:
                ledger.initialise(self.jobs, self.people)
            resumed = self.jobs.resume(self.config.model_tries)
            greetings = self.jobs.greetings_resume()
            self.rt.work_budget = self.config.send_wait
            self.rt.start(require_inbox=False)
            if self.config.open:
                self.door = self.door_factory(self.rt).open()
            if any(kb.sync_hours for kb in self.config.active_knowledge):
                slot = self.router.embedding_slot if self.router else None
                self.refresher = knowledge.Refresher(self.config, self.log, self.model_guard, slot)
                self.refresher.start()
        except BaseException:
            self.close()
            raise
        if any(resumed.values()):
            self.log("after the last stop: %(asked_again)d question(s) go to the model again, %(given_up)d were given up, "
                     "and %(uncertain)d answer(s) being sent are uncertain until asked again" % resumed)
        if greetings:
            self.log("after the last stop: %d greeting(s) were being sent, may have arrived, and are not sent again" % greetings)
        return self

    def close(self):
        try:
            if self.refresher is not None:
                self.refresher.close()
                self.refresher = None
            try:
                if self._pool is not None:
                    self._pool.shutdown(wait=True)
                    self._pool = None
                    self._collect()
            finally:
                self._pending.clear()
                if self.door is not None:
                    self.door.close()
                if self.rt is not None:
                    self.rt.close()
        finally:
            if self.jobs is not None:
                self.jobs.close()
            self.rt = None
            self.jobs = None
            self.door = None

    def __enter__(self):
        return self.open()

    def __exit__(self, *exc):
        self.close()

    # ------------------------------------------------------------------ the loop

    def run(self, stop):
        """Turns until stop is set. A turn that fails is said, and the next comes a few seconds later: the partner stays
        up for the others, and what failed is in the log rather than in a process that ended without a word."""
        while not stop.is_set():
            try:
                self.step()
            except Exception as error:
                # The queue says in its own words what is wrong with it. Any other error is said by where it was raised:
                # its words may quote a message, and the log names no question.
                self.log("a turn failed with %s%s. The next comes in %d s."
                         % (error.__class__.__name__, ": %s" % error if storage_failed(error) else " at %s" % where_of(error), FAILED_TURN_PAUSE))
                self.stumbled = True
                stop.wait(FAILED_TURN_PAUSE)

    def step(self, wait=2):
        """Take new work, send a ready answer and use free model slots as needed."""
        if self.stumbled:
            self.pick_up()
        idle_wait = 0 if self._pending or self.held or self.jobs.has_work() else wait
        # A public-only worker can accept questions only through the door. Let either
        # its board listener or its inbox reader wake this turn. Still drain the home
        # each turn and keep the normal home wait for named partners.
        door_only = self.door is not None and not self.allowed
        self.intake(0 if door_only else idle_wait)
        self.knocks(idle_wait if door_only else 0)
        self.greetings()
        self.follow_up()
        if self.config.model_parallel == 1:
            did = self.deliver_next() or self.answer_next()
        else:
            did = self._collect()
            did = self.deliver_next() or did
            while len(self._pending) < self.config.model_parallel and self.answer_next():
                did = True
            if self._pending and not did and wait > 0:
                # Wait for the first completion, but also notice newly arrived questions.
                wait_for_model(self._pending, timeout=min(0.1, wait), return_when=FIRST_COMPLETED)
        self.prune()
        return did

    def pick_up(self):
        """After a turn that failed: what it left half done is treated as a stop would have left it.

        Before recovering abandoned rows, finish every call that still has an owner. Otherwise
        resume() would put live questions back in the queue and ask the model twice.
        """
        if self._pending:
            wait_for_model(self._pending)
            self._collect()
        resumed = self.jobs.resume(self.config.model_tries)
        greetings = self.jobs.greetings_resume()
        self.stumbled = False
        if any(resumed.values()):
            self.log("after the turn that failed: %(asked_again)d question(s) go to the model again, %(given_up)d were given up, "
                     "and %(uncertain)d answer(s) being sent are uncertain until asked again" % resumed)
        if greetings:
            self.log("after the turn that failed: %d greeting(s) were being sent, may have arrived, and are not sent again" % greetings)

    def _who(self, key):
        if not isinstance(key, str):
            return "a sender without a key"
        return self.rt.name_for_key(key) or ("key prefix %s" % hash_prefix(key) if is_key(key) else "an invalid key")

    # ------------------------------------------------------------------ what comes in

    def intake(self, wait):
        for entry in self.rt.read(wait=int(wait), limit=20):
            ask, why = protocol.parse_ask(entry, self.allowed, self.config.max_question_bytes)
            message = entry if isinstance(entry, dict) else {}
            who = self._who(message.get("from_key")) if message.get("verified") is True else "an unverified sender"
            if ask is None:
                self.jobs.refused(why)
                self.log("not answered: a message from %s over %s (%s)" % (who, message.get("via") or message.get("channel") or "https", why))
                continue
            problem, _ = self.route(ask.peer)
            if problem is not None:
                self.jobs.refused(problem)
                self.log("not answered: question %s from %s (%s)" % (ask.request_id[:8], who, problem))
                continue
            outcome, _ = self.jobs.take(ask, self.config.max_pending, self.config.max_pending_per_peer, self.config.resend_gap,
                                        separate=self.config.metering)
            if outcome in ("full", "peer_full"):
                # Not told: a partner's client asks again under the same id. Counted, so the operator sees it.
                self.jobs.refused(outcome)
            self.log("question %s from %s over %s: %s" % (ask.request_id[:8], who, ask.via, TAKEN[outcome]))

    # ------------------------------------------------------------------ what comes through the door

    def knocks(self, wait=0):
        """The open mode's way in: what keys nobody listed wrote to the door, and who poked.

        Each thing that came is taken in the order it came, and two ways of going wrong are told apart. When the queue
        cannot be written, as with a full disk, the next try may go well: the turn fails with what is left in hand, and
        the next turn begins with it, since the door hands a message over once. Anything else is about the one thing
        that came, and whoever sent it may have made it so: it is said, counted and left out, and what came behind it
        is taken as before. Tried again it would fail again, and nobody would be answered meanwhile.
        """
        if self.door is None:
            return
        self.door.tend()
        events, self.held = self.held + self.door.events(wait), []
        for index, event in enumerate(events):
            try:
                try:
                    self.came(event)
                except Exception as error:
                    if storage_failed(error):
                        raise
                    self.left_out(event, error)
            except BaseException:
                self.held = events[index:]
                raise

    def came(self, event):
        if event[0] == "message":
            self.knock(event[1], event[2])
        elif event[0] == "poke":
            self.greet(event[1])
        elif event[0] == "gone":
            self.jobs.door_gone(event[1])
            self.log("the door %s is closed: %s" % (event[1], event[2]))

    def left_out(self, event, error):
        """One thing that came and could not be taken, in a way nothing here foresaw: said, counted, and marked as read
        so that the next start does not meet it again."""
        what = {"message": "a message at the door", "poke": "a poke"}.get(event[0], "the end of a door")
        self.log("%s could not be taken (%s at %s). It is left out, and what came behind it is taken as before"
                 % (what, error.__class__.__name__, where_of(error)))
        try:
            self.jobs.refused("poke_failed" if event[0] == "poke" else "door_failed")
            if event[0] == "message":
                self.jobs.door_read(event[1], seq_of(event[2]), 1)
            elif event[0] == "poke" and seq_of(event[1]) > 0:
                self.jobs.kept("poke_cursor", seq_of(event[1]))
        except Exception as second:
            # A queue that cannot be written holds the turn, as in knocks. Anything else is let be: what could not be
            # written down for it is not written down, and it is left out all the same.
            if storage_failed(second):
                raise

    def knock(self, door, message):
        """One message that came to a door: a question for the model when it is one and the day has room for it.

        How far the door is read is written last. A stop before that hands the message over once more at the next
        start, and nothing comes of it twice: the same question is the same job, and what is no question is counted
        once more. Written first, a stop in between lost a question, and nobody was told.
        """
        config = self.config
        ask, why = protocol.parse_open(message, self.rt.keys.open, self.rt.keys.public, config.max_question_bytes)
        who = self._who(message.get("from")) if isinstance(message, dict) and message.get("verified") is True else "an unverified sender"
        if ask is None:
            self.jobs.refused("door_" + why)
            self.log("not answered: a message from %s at the door (%s)" % (who, why))
        else:
            outcome, _ = self.jobs.take(ask, config.max_pending, config.max_pending_per_peer, config.resend_gap,
                                        quota=(config.open_daily_per_key, config.open_daily_total), separate=config.metering)
            told = ""
            if outcome in ("quota_key", "quota_total", "full", "peer_full"):
                self.jobs.refused("door_" + outcome)
                # Said once a day to each key, and no more often in all than questions are answered, so that neither
                # one key nor a crowd of new ones makes this partner write without end. A full queue is said too: the
                # one who asks through the door asks once, and would otherwise wait out its whole time for nothing.
                code = BUSY if outcome in ("full", "peer_full") else outcome
                if self.jobs.notice_due(ask.peer, config.open_daily_total) and self.jobs.tell(ask, code) is not None:
                    told = ", and it is told so"
            self.log("question %s from %s at the door: %s%s" % (ask.request_id[:8], who, TAKEN[outcome], told))
        self.jobs.door_read(door, seq_of(message), 1)

    def greet(self, post):
        """A post on the board for this partner's prefix: the greeting it gets is written down, to go in its turn.

        One greeting for one post, kept by the post's id and written before how far the pokes are read. A stop in
        between meets the post once more at the next start, and finds its greeting there. What is sent, when, and how
        often is greetings()'s to say.
        """
        if not isinstance(post, dict):
            return
        key, w, post_id = post.get("key"), post.get("w"), post.get("id")
        tags = post.get("tags") if isinstance(post.get("tags"), list) else []
        # The board lists a tag under the prefix with the prefix's own, and only the exact tag is a poke for this key.
        if not is_key(key) or not isinstance(w, str) or not protocol.ADDRESS.fullmatch(w) or "poke." + self.door.prefix not in tags \
                or not isinstance(post_id, str) or not 0 < len(post_id) <= 64:
            self.jobs.refused("poke_not_one")
        elif key != self.rt.keys.public:
            if self.jobs.greeting_new(post_id, key, w, GREET_GAP, self.config.open_daily_total) in ("greeted", "full"):
                self.jobs.refused("poke_greeted")
        if seq_of(post) > 0:
            self.jobs.kept("poke_cursor", seq_of(post))

    def greetings(self):
        """The greetings that are due go, a few in a turn: to the inbox on the post, sealed to the key on the post.

        Each is marked as being sent before it goes, so one whose send was under way at a stop is not sent again: it may
        have arrived. One that is known not to have gone, as when the gate of the inbox could not be read, is tried
        again, GREET_TRIES times in all, also after a start. One whose send got no answer, or a 5xx, may have arrived
        and is not tried again: whoever poked takes none, one or the same greeting twice, and pokes again when none came.
        """
        if self.door is None or not self.config.poke:
            return
        for _ in range(GREETINGS_A_TURN):
            # The door first: a greeting is not marked as being sent while there is no address to put in it.
            address = self.door.tend()
            row = self.jobs.claim_greeting() if address is not None else None
            if row is None:
                return
            who = self._who(row["peer"])
            body = {"from": self.rt.keys.hash[:8], "post": row["post"], "reply_to": address, "text": self.config.poke_greeting, "data": protocol.hello_data()}
            outcome, detail = self.send_open(row["w"], row["peer"], body)
            if outcome == "stored":
                self.jobs.greeting_ended(row, "sent")
                self.log("%s poked, and was told where the door is" % who)
            elif outcome == "unknown":
                self.jobs.greeting_ended(row, "uncertain", detail[:300])
                self.jobs.refused("poke_unknown")
                self.log("%s poked, and the greeting may or may not have arrived (%s). It is not sent again" % (who, detail))
            elif outcome == "later" and row["tries"] < GREET_TRIES:
                # The service was busy or out of reach before anything went, as while it starts again. Whoever poked
                # waits for the greeting, so it is tried again as an answer is.
                self.jobs.greeting_ended(row, "waiting", detail[:300], NOT_SENT_RETRY)
                self.log("%s poked, and the greeting did not go (%s); it is tried again in %d s" % (who, detail, NOT_SENT_RETRY))
            else:
                self.jobs.greeting_ended(row, "given_up", ("%s: %s" % (outcome, detail))[:300])
                self.jobs.refused("poke_" + outcome)
                self.log("%s poked, and was not told where the door is (%s: %s)" % (who, outcome, detail))

    def send_open(self, to, key, body):
        """One message through the door, as Door.send gives it. A send that fails in a way it did not foresee is a
        message that does not go, and never a turn that fails: the address and the key are a stranger's to choose."""
        try:
            return self.door.send(to, key, body)
        except Exception as error:
            return "refused", "the send failed with %s at %s" % (error.__class__.__name__, where_of(error))

    def route(self, peer):
        """Whether an answer may go to peer, and the most content its route takes: (problem or None, max_content or None).

        Only a sealed route is taken, and only a partner in the home's book. Without a route, an answer goes over the
        aamio service only when allow_https says so. The routes are read at each question and each answer, so a profile
        made readable in between stops the answer.
        """
        if self.rt.partner_by_key(peer) is None:
            return "not_a_partner", None
        try:
            listing = transports.listing(self.rt)
        except Exception as error:
            return "routes_unreadable: %s" % code_of(error), None
        profiles = {profile.get("name"): profile for profile in listing.get("profiles", [])}
        row = next((binding for binding in listing.get("bindings", []) if binding.get("key") == peer), None)
        if row is None or not row.get("routes"):
            return (None, None) if self.config.allow_https else ("no_route", None)
        chosen = [profiles.get(route.get("profile")) or {} for route in row["routes"]]
        if any(profile.get("mode") != "sealed" for profile in chosen):
            return "not_sealed", None
        # The core sends over the first route.
        limit = chosen[0].get("max_content")
        return None, limit if isinstance(limit, int) else None

    # ------------------------------------------------------------------ the model

    def answer_next(self):
        if len(self._pending) >= self.config.model_parallel:
            return False
        job = self.jobs.claim_question(no_replay=self.router is not None, metering=self.config.metering)
        if job is None:
            return False
        usage = None
        if self.config.metering and job["reply_to"] is None:
            customer = self.people.get(job["peer"])
            if customer is None:  # revoked while queued
                self.jobs.failed(job, "not_allowed")
                return True
            problem = ledger.check(self.jobs, job, customer)
            if problem:
                self.jobs.model_failed(job, problem, False, 1, 0)
                return True
            usage = model.Usage(customer.models, output_limit=ledger.output_limit(self.jobs, customer))
        # The same admission checks as for a documentation miss, including already spent ids.
        # A fixed reply never enters a generation thread or exposes the FAQ to a model.
        approved, source = faq.lookup(self.config, job["question"])
        if approved is not None:
            saved_source = "faq_missing" if source == "missing" else "faq"
            self.jobs.answered(job, approved, source=saved_source if self.config.model_info else "fixed")
            self.log("FAQ reply ready for question %s" % job["request_id"][:8])
            return True
        began = time.monotonic()
        if self.config.model_parallel > 1:
            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=self.config.model_parallel, thread_name_prefix="ollama")
            future = self._pool.submit(self._generate, job["question"], usage)
            self._pending[future] = (job, began, usage)
            return True
        return self._save_model_result(job, began, usage, lambda: self._generate(job["question"], usage))

    def _generate(self, question, usage):
        # Context belongs to this generation, not to the thread pool or the next job.
        metering = usage.track() if usage is not None else nullcontext()
        disclosure = model.answer_info() if self.config.model_info else nullcontext({})
        with metering, disclosure as info:
            if usage is not None and self.router is None:
                model.require_allowed(self.config.model)
            text = self._ask_model(question)
            return text, protocol.model_info(**info)

    def _ask_model(self, question):
        if self.router is not None:
            return self.router.answer(question, self.chat)
        config = self.config
        options = {} if config.think is None else {"think": config.think}
        system, timeout = config.system, config.model_timeout
        if config.default_knowledge:
            kb, = config.active_knowledge
            deadline = time.monotonic() + timeout
            prompt = knowledge.prepare(kb, question, deadline, self.model_guard)
            if prompt is None:
                return model.knowledge_miss(protocol.fit(kb.missing, config.max_answer_bytes)[0])
            rules, question = prompt
            system += "\n\n" + rules
            timeout = deadline - time.monotonic()
            if timeout <= 0:
                raise model.ModelError("timeout", "Knowledge lookup timed out", False)
            _check_guard(self.model_guard, config.ollama_port)
        text = self.chat(config.ollama_port, config.model, system, question, timeout,
                         config.num_predict, config.temperature, config.keep_alive, **options)
        return model.generated(text, config.model, documents=bool(config.default_knowledge))

    def _collect(self):
        collected = False
        for future, (job, began, usage) in list(self._pending.items()):
            if future.done():
                self._save_model_result(job, began, usage, future.result)
                del self._pending[future]
                collected = True
        return collected

    def _save_model_result(self, job, began, usage, result):
        config = self.config
        try:
            text, info = result()
        except model.ModelError as error:
            after = self.jobs.model_failed(job, error.code, error.retryable, config.model_tries, MODEL_RETRY,
                                           partial=None if usage is not None else error.partial,
                                           max_answer_bytes=error.max_answer_bytes, worked=usage is not None and usage.started)
            self.log("the model did not answer question %s (%s, try %d of %d): %s" % (job["request_id"][:8], error.code, job["model_tries"], config.model_tries,
                                                                                    "asked again later" if after["state"] == "received" else "the asker gets an error"))
            return True
        except Exception as error:
            # Whatever else goes wrong in the call is the model's failure, not the loop's.
            self.jobs.model_failed(job, "failed", True, config.model_tries, MODEL_RETRY,
                                   worked=usage is not None and usage.started)
            self.log("the model call for question %s failed with %s" % (job["request_id"][:8], error.__class__.__name__))
            return True
        if usage is None or usage.local_notice:
            self.jobs.answered(job, text, **info)
        else:
            problem, limit = self._delivery_route(job["peer"])
            if problem == "transport_down":
                # Retain a complete answer for a disconnected partner. Recheck actual room at send time.
                problem, limit = self.route(job["peer"])

            def fits(signed):
                data = protocol.reply_data(job["request_id"])
                if signed:
                    data["ollama"]["receipt"] = signed
                room = self._room(data, limit)
                return problem is None and room >= 16 and protocol.json_size(text) <= room

            source = info.get("source") if info.get("model") == usage.model else None
            saved = ledger.settle(self.jobs, job, self.people[job["peer"]], text, usage,
                                  self.rt.keys if config.receipts else None, fits, source=source)
            if saved["kind"] == "error":
                self.log("not charged: %s (%s)" % (job["request_id"][:8], saved["code"]))
                return True
        self.log("the model answered question %s in %.1f s, %d bytes" % (job["request_id"][:8], time.monotonic() - began, len(text.encode("utf-8"))))
        return True

    # ------------------------------------------------------------------ sending

    def _room(self, data, max_content):
        """Budget JSON text separately from metadata for the service or a sealed transport."""
        shell = {"from": "0" * 8, "text": "", "data": data, "re": "0" * 64, "seen": "0" * 64}
        if max_content is None:
            max_content = SERVICE_BODY_BYTES
            shell["reply_to"] = "a" * 20
        overhead = len(json.dumps(shell, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        return min(self.config.max_answer_bytes, max_content - overhead - ROOM_MARGIN)

    def _reply_data(self, job, limit):
        """Recheck opt-in on every send. Text and any signed receipt always take precedence."""
        data = protocol.reply_data(job["request_id"], job["kind"] or "answer", job["code"])
        if job["via"] != "door" and "receipt_json" in job.keys() and job["receipt_json"]:
            data["ollama"]["receipt"] = json.loads(job["receipt_json"])
        if self.config.model_info and job["kind"] == "answer":
            source = "missing" if job["answer_source"] == "faq_missing" else job["answer_source"]
            info = protocol.model_info(source, job["answer_model"])
            if info:
                candidate = {**data, "ollama": {**data["ollama"], **info}}
                if self._room(candidate, limit) >= max(16, protocol.json_size(job["answer"])):
                    return candidate
        return data

    def _delivery_route(self, peer):
        problem, limit = self.route(peer)
        if problem or limit is None:
            return problem, limit
        # Opening a transport can wait for hardware. Do this only when sending.
        # Earlier core versions only expose the configured content limit.
        try:
            limits = getattr(self.rt.transport_service(), "limits", None)
            if limits is None:
                return None, limit
            actual = limits(unb64url(peer), wait=self.config.send_wait)
            if not actual["sealed"]:
                return "not_sealed", None
            return None, min(limit, actual["max_content"])
        except Exception as error:
            code = code_of(error)
            # Not up within send_wait: nothing went, as when a send finds no session on the medium. The answer is
            # kept and tried again, as it was before the transport was asked what it carries.
            return (code if code == "transport_down" else "transport_limits: %s" % code), None

    def deliver_next(self):
        job = self.jobs.claim_answer()
        if job is None:
            return False
        rid, who = job["request_id"][:8], self._who(job["peer"])
        if job["via"] == "door":
            return self.deliver_open(job, rid, who)
        problem, max_content = ("not_allowed", None) if job["peer"] not in self.allowed else self._delivery_route(job["peer"])
        data = self._reply_data(job, max_content)
        room = self._room(data, max_content)
        metered = "metered" in job.keys() and job["metered"]
        whole = metered or job["answer_source"] in FAQ_SOURCES
        if problem is None and (room < 16 or (whole and protocol.json_size(job["answer"]) > room)):
            problem = "no_room: the route's profile takes %s bytes" % max_content
        if problem == "transport_down":
            after = self.jobs.not_sent(job, problem, NOT_SENT_RETRY, NOT_SENT_GIVE_UP)
            self.log("the answer to %s for %s did not go (%s): %s" % (rid, who, problem, "tried again later" if after["state"] == "ready" else after["state"]))
            return True
        if problem is not None:
            self.jobs.failed(job, problem)
            self.log("the answer to %s for %s cannot go (%s); asked again, it is tried again" % (rid, who, problem))
            return True
        text, cut = protocol.fit(job["answer"], room)
        try:
            sent = self.rt.send(job["peer"], text, data=data, answers=job["envelope_sha"])
        except SendFailed as error:
            # Over the aamio service. Unknown: no answer came, and the core may still deliver it from its outbox.
            if error.outcome == "unknown":
                after = self.jobs.sent(job, "unknown", None, error.message_id, self.config.resend_not_stored)
            else:
                after = self.jobs.failed(job, "refused by the service (HTTP %s)" % error.status)
            self.log("the answer to %s for %s: %s" % (rid, who, after["note"] or after["state"]))
            return True
        except Exception as error:
            code = code_of(error)
            if code in ("carry_not_sent", "transport_down"):
                # Nothing went: the partner did not answer on the medium within send_wait, or the transport stopped
                # after it said what it carries. The core raises both before the message is in its outbox.
                after = self.jobs.not_sent(job, code, NOT_SENT_RETRY, NOT_SENT_GIVE_UP)
            else:
                after = self.jobs.failed(job, code)
            self.log("the answer to %s for %s did not go (%s): %s" % (rid, who, code, "tried again later" if after["state"] == "ready" else after["state"]))
            return True
        status = sent.get("status") or ("stored" if sent.get("message_id") else "unknown")
        ended = ended_of(sent) if sent.get("via") else None
        after = self.jobs.sent(job, status, ended, sent.get("mark") or sent.get("message_id"), self.config.resend_not_stored)
        self.log("the answer to %s went to %s over %s%s: %s%s, now %s" % (rid, who, sent.get("via") or "the aamio service", ", cut to fit" if cut else "",
                                                                          status, " (%s)" % ended if ended else "", after["state"]))
        return True

    def deliver_open(self, job, rid, who):
        """An answer to a key nobody listed: to the address its question named, sealed to the key that asked.

        It goes through the door and not through the home, so the work this machine does for it is bounded, see
        door.py. stored means the service took it into the inbox at that address: there is no receipt from a key that
        is no partner, so that is as far as delivered says here."""
        if self.door is None or not job["reply_to"]:
            self.jobs.failed(job, "open is off" if self.door is None else "no address to answer at")
            self.log("the answer to %s for %s cannot go (%s)" % (rid, who, "open is off in the configuration" if self.door is None else "the question named no address"))
            return True
        data = self._reply_data(job, None)
        text, cut = protocol.fit(job["answer"], self._room(data, None))
        if cut and job["answer_source"] in FAQ_SOURCES:
            self.jobs.failed(job, "no_room: the complete FAQ reply does not fit")
            self.log("the FAQ reply to %s for %s cannot go in full" % (rid, who))
            return True
        body = {"from": self.rt.keys.hash[:8], "text": text, "data": data, "re": job["envelope_sha"]}
        address = self.door.tend()
        if address is not None:
            # Where the next question goes: the door in use now, which may be a newer one than the question came to.
            body["reply_to"] = address
        outcome, detail = self.send_open(job["reply_to"], job["peer"], body)
        if outcome == "stored":
            after = self.jobs.sent(job, "stored", None, detail, 0)
        elif outcome == "unknown":
            after = self.jobs.sent(job, "unknown", None, None, 0)
        elif outcome == "later":
            after = self.jobs.not_sent(job, detail, NOT_SENT_RETRY, NOT_SENT_GIVE_UP)
        else:
            after = self.jobs.failed(job, ("%s: %s" % (outcome, detail))[:300])
        self.log("the answer to %s for %s at %s%s: %s%s, now %s" % (rid, who, job["reply_to"], ", cut to fit" if cut else "", outcome,
                                                                 "" if outcome == "stored" else " (%s)" % detail, after["state"]))
        return True

    def follow_up(self):
        """Answers a transport still carried when the send returned: the outbox says how each ended."""
        now = time.monotonic()
        if now - self.followed_at < FOLLOW_EVERY:
            return
        self.followed_at = now
        waiting = self.jobs.submitted()
        if not waiting:
            return
        service = self.rt.transport_service()
        outcomes = {item["mark"]: item["outcome"] for item in service.outbox()} if service is not None else {}
        for job in waiting:
            outcome = outcomes.get(job["send_ref"])
            if outcome == "waiting":
                continue
            after = self.jobs.followed(job, outcome)
            self.log("the answer to %s for %s: %s" % (job["request_id"][:8], self._who(job["peer"]), after["state"]))

    def prune(self):
        now = time.monotonic()
        if now - self.pruned_at < PRUNE_EVERY:
            return
        self.pruned_at = now
        gone = self.jobs.prune(self.config.keep_hours * 3600)
        if gone:
            self.log("%d job(s) older than %d hours were deleted, question, answer and all" % (gone, self.config.keep_hours))

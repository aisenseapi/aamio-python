"""The model partner's loop: what comes is read, the model answers, the answer goes back, and jobs.py keeps account.

One thread does it all, in turn: a read with a short wait, then at most one answer sent or one question put to the
model. The runtime's listener and transports go on in the background meanwhile, so what comes while the model works
waits in the runtime until the next read, and receipts go on as before. The model is asked one question at a time.

The home is the worker's own. It holds it for as long as it runs, and reads every message that comes to it: what is
not a question it may answer is counted and dropped, never answered.
"""

import json
import time

from aamio import transports
from aamio.errors import code_of
from aamio.runtime import Runtime, SendFailed

from . import model, protocol
from .jobs import Jobs

FOLLOW_EVERY = 5          # seconds between looks at the outbox for answers a transport still carries
PRUNE_EVERY = 600         # seconds between prunes of rows that are done
MODEL_RETRY = 15          # seconds before a question the model failed on is tried again, while tries are left
NOT_SENT_RETRY = 30       # seconds before an answer that could not go out at all is tried again
NOT_SENT_GIVE_UP = 7200   # seconds after the question came when an answer that never went is given up
FAILED_TURN_PAUSE = 5     # seconds after a turn that failed in a way nothing here foresaw
# What a body takes beside the answer's text, measured with the longest values re and seen can have; and a little more.
ROOM_MARGIN = 32
ENDINGS = ("not_stored", "session_unknown", "session_unknown_other")

TAKEN = {
    "new": "queued for the model",
    "same": "asked again while it is being answered; nothing more to do",
    "resend": "asked again, and the answer made already goes again",
    "too_soon": "asked again too soon after the answer went; it goes again on the next ask after resend_gap",
    "conflict": "the same id with another question: the first question stands, this one is counted and not answered",
    "full": "the queue is full; not taken, and the asker can ask again",
    "peer_full": "this partner has as many questions waiting as it may; not taken, and it can ask again",
}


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
    def __init__(self, config, runtime_factory=None, chat=None, clock=time.time, log=None):
        self.config = config
        self.allowed = frozenset(config.allowed_keys)
        self.runtime_factory = runtime_factory or self._runtime
        self.chat = chat or model.chat
        self.clock = clock
        self.log = log or (lambda line: None)
        self.rt = None
        self.jobs = None
        self.followed_at = 0.0
        self.pruned_at = 0.0
        self._said = {}

    # ------------------------------------------------------------------ opening and closing

    def _runtime(self):
        return Runtime(home=self.config.home, host=self.config.host, log=self._aamio_said)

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
        self.jobs = Jobs(self.config.jobs_path, self.clock)
        try:
            resumed = self.jobs.resume(self.config.model_tries)
            self.rt = self.runtime_factory()
            self.rt.work_budget = self.config.send_wait
            self.rt.start(require_inbox=False)
        except BaseException:
            self.close()
            raise
        if any(resumed.values()):
            self.log("after the last stop: %(asked_again)d question(s) go to the model again, %(given_up)d were given up, "
                     "and %(uncertain)d answer(s) being sent are uncertain until asked again" % resumed)
        return self

    def close(self):
        try:
            if self.rt is not None:
                self.rt.close()
        finally:
            if self.jobs is not None:
                self.jobs.close()
            self.rt = None
            self.jobs = None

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
                self.log("a turn failed with %s: %s. The next comes in %d s." % (error.__class__.__name__, error, FAILED_TURN_PAUSE))
                stop.wait(FAILED_TURN_PAUSE)

    def step(self, wait=2):
        """One turn: what came is taken, then one answer goes or the model answers one question. True when it worked."""
        self.intake(0 if self.jobs.has_work() else wait)
        self.follow_up()
        did = self.deliver_next() or self.answer_next()
        self.prune()
        return did

    def _who(self, key):
        if not isinstance(key, str):
            return "a sender without a key"
        return self.rt.name_for_key(key) or "key %s..." % key[:8]

    # ------------------------------------------------------------------ what comes in

    def intake(self, wait):
        for entry in self.rt.read(wait=int(wait), limit=20):
            ask, why = protocol.parse_ask(entry, self.allowed, self.config.max_question_bytes)
            message = entry if isinstance(entry, dict) else {}
            who = self._who(message.get("from_key"))
            if ask is None:
                self.jobs.refused(why)
                self.log("not answered: a message from %s over %s (%s)" % (who, message.get("via") or message.get("channel") or "https", why))
                continue
            problem, _ = self.route(ask.peer)
            if problem is not None:
                self.jobs.refused(problem)
                self.log("not answered: question %s from %s (%s)" % (ask.request_id[:8], who, problem))
                continue
            outcome, _ = self.jobs.take(ask, self.config.max_pending, self.config.max_pending_per_peer, self.config.resend_gap)
            self.log("question %s from %s over %s: %s" % (ask.request_id[:8], who, ask.via, TAKEN[outcome]))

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
        job = self.jobs.claim_question()
        if job is None:
            return False
        config = self.config
        began = time.monotonic()
        try:
            text = self.chat(config.ollama_port, config.model, config.system, job["question"], config.model_timeout,
                             config.num_predict, config.temperature, config.keep_alive)
        except model.ModelError as error:
            after = self.jobs.model_failed(job, error.code, error.retryable, config.model_tries, MODEL_RETRY)
            self.log("the model did not answer question %s (%s, try %d of %d): %s" % (job["request_id"][:8], error.code, job["model_tries"], config.model_tries,
                                                                                    "asked again later" if after["state"] == "received" else "the asker gets an error"))
            return True
        except Exception as error:
            # Whatever else goes wrong in the call is the model's failure, not the loop's.
            after = self.jobs.model_failed(job, "failed", True, config.model_tries, MODEL_RETRY)
            self.log("the model call for question %s failed with %s" % (job["request_id"][:8], error.__class__.__name__))
            return True
        self.jobs.answered(job, text)
        self.log("the model answered question %s in %.1f s, %d bytes" % (job["request_id"][:8], time.monotonic() - began, len(text.encode("utf-8"))))
        return True

    # ------------------------------------------------------------------ sending

    def _room(self, data, max_content):
        """The bytes the answer's text may take in JSON: the operator's limit, and under it what the route's profile takes."""
        room = self.config.max_answer_bytes
        if max_content is not None:
            shell = {"from": "0" * 8, "text": "", "data": data, "re": "0" * 64, "seen": "0" * 64}
            overhead = len(json.dumps(shell, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            room = min(room, max_content - overhead - ROOM_MARGIN)
        return room

    def deliver_next(self):
        job = self.jobs.claim_answer()
        if job is None:
            return False
        rid, who = job["request_id"][:8], self._who(job["peer"])
        problem, max_content = ("not_allowed", None) if job["peer"] not in self.allowed else self.route(job["peer"])
        data = protocol.reply_data(job["request_id"], job["kind"] or "answer", job["code"])
        room = self._room(data, max_content)
        if problem is None and room < 16:
            problem = "no_room: the route's profile takes %s bytes" % max_content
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
            if code == "carry_not_sent":
                # Nothing went: the partner did not answer on the medium within send_wait.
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

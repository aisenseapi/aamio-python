"""Optional local routing. The classifier can return only an operator-defined profile name."""

from collections import Counter
from contextlib import contextmanager
import threading
import time

from . import knowledge, language, model, protocol
from .instances import Load, pressure

_NATIVE_CHAT = model.chat


def _check_guard(guard, port):
    if guard is None:
        return
    try:
        if guard(port):
            return
    except (OSError, RuntimeError):
        pass  # The listener or process may disappear while it is being inspected.
    raise model.ModelError("unreachable", "Local instance unavailable", False)


def decide(router, profiles, question, deadline, keep_alive, guard=None):
    """Use an explicit length rule or a local /v1/systemone model. No history or peer identity."""
    if router.long_question_chars:
        if len(question.strip()) < router.long_question_chars:
            return router.fallback
        return next(p.name for p in profiles if p.name != router.fallback)
    port = router.ollama_port

    def budget():
        left = deadline - time.monotonic()
        if left <= 0:
            raise model.ModelError("timeout", "The routing deadline expired", False)
        return left

    _check_guard(guard, port)
    model.where(port, router.model, timeout=budget())
    criteria = {p.name: p.description for p in profiles}
    payload = {"model": router.model, "state": question, "keep_alive": keep_alive,
               "questions": {"route": {"type": "choice",
                                       "instructions": router.instructions,
                                       "criteria": criteria}}}
    status, raw = model._call(port, "POST", "/v1/systemone", payload, budget())
    budget()
    if status != 200:
        raise model.ModelError("http_%d" % status, "Decision model unavailable", False)
    data = model._json(raw, "the local decision")
    if not isinstance(data, dict) or model._elsewhere(data) or data.get("model") != router.model:
        raise model.ModelError("invalid", "Unexpected decision model", False)
    answers = data.get("answers")
    route = answers.get("route") if isinstance(answers, dict) else None
    if isinstance(route, dict) and route.get("type") == "choice":
        choice = route.get("choice")
        if isinstance(choice, str) and choice in criteria:
            model.record_usage(router.model, data, internal=True)
            return choice
    raise model.ModelError("invalid", "Expected a configured profile", False)


class Router:
    """One instance per worker. No network operations under the scheduler lock."""

    def __init__(self, config, *, guard=None):
        self.config = config
        self.settings = config.router
        self.profiles = {p.name: p for p in config.profiles}
        self.fallback = self.profiles[self.settings.fallback]
        self.collections = {kb.name: kb for kb in config.active_knowledge}
        self.guard = guard
        self.instances = {i.port: i for i in config.instances}
        decision = self.instances.get(self.settings.ollama_port)
        self.classifiers = threading.BoundedSemaphore(min(self.settings.max_parallel,
                                                         decision.max_parallel if decision else 32))
        self.lock = threading.Condition()
        self.active = Counter()
        self.ports = Counter()
        self.by_profile = Counter()
        self.served = Counter()
        self.counters = Counter()
        self.elapsed_ms = Counter()
        self.load = Load() if self.settings.adaptive else None
        if self.load:
            self.load.current()

    def snapshot(self):
        with self.lock:
            return {"counts": dict(self.counters), "duration_ms": dict(self.elapsed_ms),
                    "active": dict(self.active)}

    def count(self, event, start=None):
        with self.lock:
            self.counters[event] += 1
            if start is not None:
                self.elapsed_ms[event] += round(1000 * (time.monotonic() - start))

    def _unclassified(self, question):
        # Never guess a product answer on selector failure. Intentional general choices stay general.
        for kb in self.collections.values():
            if kb.keywords and knowledge.matches(kb, question):
                self.count("knowledge.unclassified")
                raise model.ModelError("unreachable", "Knowledge selector unavailable", False)
        return self.fallback

    def choose(self, question):
        if self.load:
            self.load.current()
        begin = time.monotonic()
        if self.settings.long_question_chars:
            name = decide(self.settings, self.config.profiles, question, begin, self.config.keep_alive)
            self.count("choice." + name, begin)
            return self.profiles[name]
        wait = min(self.settings.timeout_ms / 1000, self.config.model_timeout / 2)
        if not self.classifiers.acquire(timeout=wait):
            self.count("router.busy", begin)
            return self._unclassified(question)
        port = self.settings.ollama_port
        with self.lock:
            if port in self.instances and self.ports[port] >= self.instances[port].max_parallel:
                self.classifiers.release()
                self.count("router.busy", begin)
                return self._unclassified(question)
            self.ports[port] += 1
        try:
            name = decide(self.settings, self.config.profiles, question, begin + wait, self.config.keep_alive,
                          self.guard)
        except (model.ModelError, OSError, ValueError, RecursionError) as exc:
            reason = exc.code if isinstance(exc, model.ModelError) else "invalid"
            self.count("router." + reason, begin)
            return self._unclassified(question)
        finally:
            with self.lock:
                self.ports[port] -= 1
                self.lock.notify_all()
            self.classifiers.release()
        self.count("choice." + name, begin)
        return self.profiles[name]

    def reserve(self, profile, skipped, until):
        eligible = [p for p in profile.ollama_ports if p not in skipped]
        if not eligible:
            return None
        samples = self.load.current() if self.load and len(eligible) > 1 else {}
        devices = {p: self.instances[p].device.lower() for p in eligible if p in self.instances}
        adaptive = samples and all(devices.get(p) in samples for p in eligible)

        def priority(port):
            penalty = pressure(samples[devices[port]]) if adaptive else 0
            return penalty, self.ports[port], self.served[port]

        with self.lock:
            while True:
                ports = [p for p in eligible if self.by_profile[profile.name, p] < profile.max_per_instance
                         and (p not in self.instances or self.ports[p] < self.instances[p].max_parallel)]
                if ports and self.active[profile.name] < profile.max_parallel:
                    break
                # A short answer on the other card may finish before a slow
                # slot opens on this one. Do not downgrade that request at once.
                left = until - time.monotonic()
                if left <= 0 or (profile is not self.fallback and self.active[profile.name] >= profile.max_parallel
                                 and not profile.verify_intent and profile.translate_via == "off"):
                    return None
                self.lock.wait(left)
            port = min(ports, key=priority)
            self.active[profile.name] += 1
            self.by_profile[profile.name, port] += 1
            self.ports[port] += 1
            self.served[port] += 1
            return port

    @contextmanager
    def embedding_slot(self, kb, limit=None, *, until=None):
        # Embedding and generation may share an instance. Give the slot back before reserving for chat.
        port = kb.ollama_port
        with self.lock:
            if port in self.instances and self.ports[port] >= self.instances[port].max_parallel:
                self.count("embedding.wait")
                if until is None or not self.lock.wait_for(
                        lambda: self.ports[port] < self.instances[port].max_parallel,
                        timeout=max(0, until - time.monotonic())):
                    self.count("embedding.busy")
                    raise model.ModelError("unreachable", "Embedding instance busy", False, max_answer_bytes=limit)
            self.ports[port] += 1
        try:
            yield
        finally:
            with self.lock:
                self.ports[port] -= 1
                self.lock.notify_all()

    def _limit(self, profile):
        if profile.max_answer_bytes is not None:
            return min(profile.max_answer_bytes, self.config.max_answer_bytes)

    @contextmanager
    def _language_errors(self, profile):
        try:
            yield
        except model.ModelError as exc:
            # Neither an intermediate answer nor a partial translation is a peer reply.
            self.count("language.failed")
            raise model.ModelError(exc.code, "Local language processing failed", False,
                                   max_answer_bytes=self._limit(profile)) from None

    def _verify_choice(self, first, question, chat, deadline):
        if first.knowledge and first is not self.fallback and not knowledge.matches(self.collections[first.knowledge], question):
            self.count("knowledge.skipped")
            # Only an original general choice can trigger a search for a better profile.
            return self.fallback
        if first.knowledge:
            if not first.verify_intent or not language.TRANSFORM.match(question):
                return first
            candidate = first
        else:
            matched = [p for p in self.profiles.values() if p.verify_intent
                       and knowledge.matches(self.collections[p.knowledge], question)]
            if not matched:
                return first
            if len(matched) > 1:
                self.count("knowledge.ambiguous")
                raise model.ModelError("invalid", "Ambiguous knowledge profile", False)
            candidate = matched[0]

        def run(stage, system, text, tokens):
            return self._generate(candidate, text, chat, deadline, system=system, tokens=tokens, stage=stage)

        with self._language_errors(candidate):
            if language.wants_reference(run, question, candidate.description,
                                        self.collections[candidate.knowledge].keywords):
                self.count("language.product")
                return candidate
        self.count("language.other")
        return self.fallback if first is candidate else first

    def answer(self, question, chat):
        deadline = time.monotonic() + self.config.model_timeout
        chosen = self.choose(question)
        first = self._verify_choice(chosen, question, chat, deadline)
        if chosen.knowledge and first.knowledge and first.knowledge != chosen.knowledge:
            # A documentation fallback must not search a different collection after a rejection.
            self.count("knowledge.miss")
            return self._missing(chosen)
        if not first.knowledge and first is not self.fallback:
            result = self._generate(first, question, chat, deadline)
            if result is not None:
                return self._fit(first, result)
            self.count("fallback." + first.name)
            first = self.fallback
        if not first.knowledge:
            return self._fit(first, self._generate(first, question, chat, deadline))
        return self._document(first, question, chat, deadline)

    def _fit(self, profile, result, translated=False):
        # Fit once, before queueing. A later transport can only reduce this allowance.
        limit = self._limit(profile)
        if limit is not None or translated:
            result, cut = protocol.fit(result, limit or self.config.max_answer_bytes)
            if cut:
                self.count("language.trimmed" if translated else "trimmed." + profile.name)
                model.reject_metered_cut()
        return model.generated(result, profile.model, documents=bool(profile.knowledge))

    def _missing(self, profile):
        kb = self.collections[profile.knowledge]
        return model.knowledge_miss(protocol.fit(kb.missing, self._limit(profile) or self.config.max_answer_bytes)[0])

    def _document(self, profile, question, chat, deadline):
        kb = self.collections[profile.knowledge]
        limit = self._limit(profile)
        pivot = profile.translate_via

        def run(stage, system, text, tokens):
            return self._generate(profile, text, chat, deadline, system=system, tokens=tokens, stage=stage)

        def lookup(query):
            started = time.monotonic()
            try:
                wait = min(deadline, started + 3) if profile.verify_intent or pivot != "off" else None
                with self.embedding_slot(kb, limit, until=wait):
                    prompt = knowledge.prepare(kb, query, deadline, self.guard, limit)
            except model.ModelError:
                self.count("knowledge.failed", started)
                raise
            if prompt is None:
                self.count("knowledge.miss", started)
                return None
            self.count("knowledge.hit", started)
            rules, message = prompt
            system, _ = profile.generation(self.config)
            return self._generate(profile, message, chat, deadline, system=system + "\n\n" + rules)

        if not knowledge.matches(kb, question):
            self.count("knowledge.miss")
            return self._missing(profile)
        if pivot != "off":
            with self._language_errors(profile):
                source = language.detect(run, question)
                if source is not None and source not in kb.languages:
                    self.count("language.translated")
                    query = language.translate(run, "query", question, source, pivot, profile.num_predict)
                    if not knowledge.matches(kb, query) or len(query.encode("utf-8")) > self.config.max_question_bytes:
                        raise model.ModelError("invalid", "Unusable translated question", False)
                    answer = lookup(query)
                    if answer is None:
                        return self._missing(profile)
                    result = language.translate(run, "reply", answer, pivot, source, profile.num_predict)
                    self.count("language.completed")
                    return self._fit(profile, result, translated=True)
                self.count("language.direct" if source else "language.unknown")
        result = lookup(question)
        return self._missing(profile) if result is None else self._fit(profile, result)

    def _generate(self, profile, question, chat, deadline, *, system=None, tokens=None, stage=None):
        """Return None only if an ordinary profile ran out of slots before sending."""
        model.require_allowed(profile.model)
        cfg = self.config
        last_error = None
        skipped = set()
        limit = self._limit(profile)
        default, temperature = profile.generation(cfg)
        system = default if system is None else system
        prefix = "language." + stage + "." if stage else ""
        think = profile.think
        if stage:
            temperature = 0.0
            # Do not require a thinking switch from a model that never declared one.
            if think is not None:
                think = False
        until = min(deadline, time.monotonic() + (20 if profile is self.fallback and not stage else 3))
        while (port := self.reserve(profile, skipped, until)) is not None:
            try:
                # Only preflight is safe to repeat. Nothing in the guard or /show contains the question.
                try:
                    _check_guard(self.guard, port)
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise model.ModelError("timeout", "Model admission timed out", False)
                    model.where(port, profile.model, timeout=min(2, left), think=think)
                except model.ModelError as exc:
                    last_error = exc
                    self.count(prefix + "unavailable." + profile.name)
                    skipped.add(port)
                    continue
                left = deadline - time.monotonic()
                if left <= 0:
                    raise model.ModelError("timeout", "Model admission timed out", False, max_answer_bytes=limit)
                args = {} if think is None else {"think": think}
                self.count(prefix + "sent." + profile.name)
                started = time.monotonic()
                try:
                    generate = model._chat_verified if chat is _NATIVE_CHAT else chat
                    with model.generation_stage(stage):
                        result = generate(port, profile.model, system, question, left, tokens or profile.num_predict,
                                          temperature, cfg.keep_alive, **args)
                    if time.monotonic() > deadline:
                        raise model.ModelError("timeout", "The model answered after the deadline", False)
                except Exception as exc:
                    self.count(prefix + "error." + profile.name, started)
                    if limit is None:
                        raise
                    if isinstance(exc, model.ModelError):
                        raise model.ModelError(exc.code, str(exc), exc.retryable, exc.partial,
                                               max_answer_bytes=limit) from exc
                    raise model.ModelError("failed", "The model call failed", False, max_answer_bytes=limit) from exc
                self.count(prefix + "answered." + profile.name, started)
                return result
            finally:
                with self.lock:
                    self.ports[port] -= 1
                    self.active[profile.name] -= 1
                    self.by_profile[profile.name, port] -= 1
                    self.lock.notify_all()
        if profile is not self.fallback and not profile.knowledge:
            return None
        if last_error is not None:
            last_error.max_answer_bytes = limit
            raise last_error
        raise model.ModelError("unreachable", "All permitted model slots are busy", False, max_answer_bytes=limit)

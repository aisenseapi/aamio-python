"""Optional local routing. The classifier can return only an operator-defined profile name."""

from collections import Counter
from contextlib import contextmanager
import threading
import time

from . import knowledge, model, protocol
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
    """Use only a local /v1/systemone model. No history, system prompt, peer or address."""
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
                if left <= 0 or (profile is not self.fallback and self.active[profile.name] >= profile.max_parallel):
                    return None
                self.lock.wait(left)
            port = min(ports, key=priority)
            self.active[profile.name] += 1
            self.by_profile[profile.name, port] += 1
            self.ports[port] += 1
            self.served[port] += 1
            return port

    @contextmanager
    def embedding_slot(self, kb, limit=None):
        # Embedding and generation may share an instance. Give the slot back before reserving for chat.
        port = kb.ollama_port
        with self.lock:
            if port in self.instances and self.ports[port] >= self.instances[port].max_parallel:
                raise model.ModelError("unreachable", "Embedding instance busy", False, max_answer_bytes=limit)
            self.ports[port] += 1
        try:
            yield
        finally:
            with self.lock:
                self.ports[port] -= 1
                self.lock.notify_all()

    def answer(self, question, chat):
        cfg = self.config
        deadline = time.monotonic() + cfg.model_timeout
        first = self.choose(question)
        last_error = None
        if first.knowledge and first is not self.fallback and not knowledge.matches(self.collections[first.knowledge], question):
            self.count("knowledge.skipped")
            first = self.fallback
        # A saturated document profile must never turn into an ungrounded guess.
        options = (first,) if first is self.fallback or first.knowledge else (first, self.fallback)
        for profile in options:
            skipped = set()
            limit = profile.max_answer_bytes
            if limit is not None:
                limit = min(limit, cfg.max_answer_bytes)
            system, temperature = profile.generation(cfg)
            if profile.knowledge:
                kb = self.collections[profile.knowledge]
                started = time.monotonic()
                try:
                    with self.embedding_slot(kb, limit):
                        prompt = knowledge.prepare(kb, question, deadline, self.guard, limit)
                except model.ModelError:
                    self.count("knowledge.failed", started)
                    raise
                if prompt is None:
                    self.count("knowledge.miss", started)
                    return protocol.fit(kb.missing, limit or cfg.max_answer_bytes)[0]
                self.count("knowledge.hit", started)
                rules, question = prompt
                system = system + "\n\n" + rules
            until = min(deadline, time.monotonic() + (20 if profile is self.fallback else 3))
            while (port := self.reserve(profile, skipped, until)) is not None:
                try:
                    # Only preflight is safe to repeat. Nothing in the guard or /show contains the question.
                    try:
                        _check_guard(self.guard, port)
                        left = deadline - time.monotonic()
                        if left <= 0:
                            raise model.ModelError("timeout", "Model admission timed out", False)
                        model.where(port, profile.model, timeout=min(2, left), think=profile.think)
                    except model.ModelError as exc:
                        last_error = exc
                        self.count("unavailable." + profile.name)
                        skipped.add(port)
                        continue
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise model.ModelError("timeout", "Model admission timed out", False, max_answer_bytes=limit)
                    args = {} if profile.think is None else {"think": profile.think}
                    self.count("sent." + profile.name)
                    started = time.monotonic()
                    try:
                        generate = model._chat_verified if chat is _NATIVE_CHAT else chat
                        result = generate(port, profile.model, system, question, left, profile.num_predict,
                                          temperature, cfg.keep_alive, **args)
                        if time.monotonic() > deadline:
                            raise model.ModelError("timeout", "The model answered after the deadline", False)
                    except Exception as exc:
                        self.count("error." + profile.name, started)
                        if limit is None:
                            raise
                        if isinstance(exc, model.ModelError):
                            raise model.ModelError(exc.code, str(exc), exc.retryable, exc.partial,
                                                   max_answer_bytes=limit) from exc
                        raise model.ModelError("failed", "The model call failed", False, max_answer_bytes=limit) from exc
                    # Fit before queueing so retries and restarts retain this profile's cap.
                    # The worker checks the current route's smaller allowance at delivery.
                    if limit is not None:
                        result, cut = protocol.fit(result, limit)
                        if cut:
                            self.count("trimmed." + profile.name)
                    self.count("answered." + profile.name, started)
                    return result
                finally:
                    with self.lock:
                        self.ports[port] -= 1
                        self.active[profile.name] -= 1
                        self.by_profile[profile.name, port] -= 1
                        self.lock.notify_all()
            if profile is not self.fallback and not profile.knowledge:
                self.count("fallback." + profile.name)
        if last_error is not None:
            last_error.max_answer_bytes = limit
            raise last_error
        raise model.ModelError("unreachable", "All permitted model slots are busy", False, max_answer_bytes=limit)

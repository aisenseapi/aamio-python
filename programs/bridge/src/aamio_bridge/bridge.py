"""A fixed two-sided link. No home, key material, receipts or disk queue."""
import hashlib
import math
import secrets
import time
from collections import Counter, deque
from dataclasses import dataclass

from aamio import carry
from aamio.transport_host import Reassembly


OVERHEAD = carry.SEALED_OUTER + carry.INNER_HEAD + carry.SIGNATURE + carry.MAC
SIDES = ("left", "right")
OTHER = {"left": "right", "right": "left"}


def destination(envelope):
    """Check the public layout only. The endpoint still has to authenticate it."""
    if not envelope.startswith(carry.MAGIC + bytes([carry.SEALED])):
        raise carry.CarryRefused("sealed_only")
    if not OVERHEAD <= len(envelope) <= OVERHEAD + carry.MAX_CONTENT:
        raise carry.CarryRefused("bad_length")
    outer = carry.SEALED_OUTER
    if int.from_bytes(envelope[outer - 2:outer], "big") != len(envelope) - outer:
        raise carry.CarryRefused("bad_length")
    return envelope[5:9]


@dataclass(frozen=True)
class Link:
    frame_bytes: int
    max_frames: int
    buffer_bytes: int
    bytes_per_second: int

    def __post_init__(self):
        if any(type(n) is not int for n in (
                self.frame_bytes, self.max_frames, self.buffer_bytes, self.bytes_per_second)):
            raise ValueError("invalid_link")
        if not (carry.FRAME_HEADER < self.frame_bytes <= 1024
                and 1 <= self.max_frames <= carry.MOST_FRAMES
                and 1 <= self.buffer_bytes <= 65578 and 1 <= self.bytes_per_second <= 1_000_000
                and self.capacity >= OVERHEAD):
            raise ValueError("invalid_link")

    @property
    def capacity(self):
        return min(self.buffer_bytes, (self.frame_bytes - carry.FRAME_HEADER) * self.max_frames,
                   carry.MAX_CONTENT + OVERHEAD)

    def minimum_time(self, size):
        return self.wire_size(size) / self.bytes_per_second

    def wire_size(self, size):
        frames = math.ceil(size / (self.frame_bytes - carry.FRAME_HEADER))
        return size + frames * carry.FRAME_HEADER

    def usable_capacity(self, queue_bytes, wait):
        """Single envelope, empty queue and full budget. The last byte must precede expiry."""
        low, high = 0, self.capacity
        while low < high:
            size = (low + high + 1) // 2
            wire = self.wire_size(size)
            if wire <= min(queue_bytes, 10 * self.bytes_per_second) and wire < wait * self.bytes_per_second:
                low = size
            else:
                high = size - 1
        return low if low >= OVERHEAD else 0


# Conservative serial demonstration defaults. Physical links need explicit matching layouts.
DEFAULT = Link(240, 8, 1848, 1000)


@dataclass
class _Pending:
    frames: list
    digest: bytes
    deadline: float
    index: int = 0
    token: str = ""
    answer_by: float = 0

    @property
    def size(self):
        return sum(map(len, self.frames))


class Bridge:
    """Single event loop. All limits apply independently in each direction."""

    def __init__(self, left_hint, right_hint, expires, *, left=DEFAULT, right=DEFAULT,
                 queue_count=8, queue_bytes=16384, wait=45, answer=12,
                 clock=time.monotonic, wall=time.time):
        if any(type(h) is not bytes or len(h) != 4 for h in (left_hint, right_hint)):
            raise ValueError("bad_hint")
        if left_hint == right_hint:
            raise ValueError("ambiguous_route")
        if type(expires) is not int or not wall() < expires < 2**63:
            raise ValueError("expired_route")
        if not (type(queue_count) is int and type(queue_bytes) is int
                and type(wait) in (int, float) and type(answer) in (int, float)
                and 1 <= queue_count <= 256 and 1 <= queue_bytes <= 2**20
                and 0 < answer <= wait <= 3600):
            raise ValueError("bad_limits")
        self.hints = {"left": left_hint, "right": right_hint}
        self.links = {"left": left, "right": right}
        self.clock, self.wall, self.expires = clock, wall, expires
        self.stop_at = clock() + (expires - wall())
        self.wait, self.answer = wait, answer
        self.max_count, self.max_bytes = queue_count, queue_bytes
        self.queues = {side: deque() for side in SIDES}
        self.rx = {s: Reassembly(clock=clock, frame_seconds=link.frame_bytes / link.bytes_per_second)
                   for s, link in self.links.items()}
        self.stats = Counter()
        self.paused_until = {s: 0 for s in SIDES}
        self.history = {s: deque() for s in SIDES}
        self.spent = Counter()
        self.closed = False
        self.generation = 0

    def _event(self, event):
        self.stats[event] += 1
        return event

    def tick(self):
        now = self.clock()
        if not self.closed and (now >= self.stop_at or self.wall() >= self.expires):
            self.closed = True
            self._event("expired_route")
        for side in SIDES:
            assembler = self.rx[side]
            for tag, group in list(assembler.groups.items()):
                if self.closed or now - group["first"] >= assembler.lifetime(group["count"]):
                    del assembler.groups[tag]
                    self._event("partial_expired")
            queue = self.queues[side]
            while queue:
                item = queue[0]
                if self.closed or now >= item.deadline:
                    self._event("tx_unknown" if item.token else "queue_expired")
                elif item.token and now >= item.answer_by:
                    self._event("tx_unknown")
                else:
                    break
                queue.popleft()

    def status(self):
        self.tick()
        capacity = min(link.usable_capacity(self.max_bytes, self.wait) for link in self.links.values())
        return {"profile": "fixed-sealed-v1-pilot",
                "budget_exhausted": self.stats.get("budget_exhausted", 0),
                "max_attempts_per_minute": 256, "nominal_seconds_per_minute": 10,
                "expires": self.expires, "closed": self.closed,
                "layout_envelope_bytes": min(link.capacity for link in self.links.values()),
                "envelope_bytes": capacity, "content_bytes": max(0, capacity - OVERHEAD),
                "events": dict(self.stats),
                "queues": {s: {"count": len(q), "bytes": sum(p.size for p in q),
                               "incomplete": len(self.rx[s].groups)} for s, q in self.queues.items()}}

    def receive(self, side, frame):
        self.tick()
        if self.closed:
            return "expired_route"
        src, dest = self.links[side], OTHER[side]
        if len(frame) > src.frame_bytes:
            return self._event("frame_too_large")
        if len(frame) >= carry.FRAME_HEADER and frame[8] > src.max_frames:
            return self._event("too_many_frames")
        assembler = self.rx[side]
        before = assembler.dropped
        try:
            data = assembler.add(frame)
            if data is None:
                return "partial"
            hint = destination(data)
        except carry.CarryRefused as exc:
            return self._event(exc.code)
        finally:
            if assembler.dropped != before:
                self.stats["partial_dropped"] += assembler.dropped - before
        if hint != self.hints[dest]:
            return self._event("same_side" if hint == self.hints[side] else "unknown_route")
        link = self.links[dest]
        if len(data) > min(src.capacity, link.capacity):
            return self._event("route_too_small")
        q = self.queues[dest]
        digest = hashlib.sha256(data).digest()
        if any(entry.digest == digest for entry in q):
            return self._event("coalesced")
        now = self.clock()
        deadline = min(now + self.wait, self.stop_at)
        if now + link.minimum_time(len(data)) >= deadline:
            return self._event("insufficient_time")
        item = _Pending(carry.split(data, link.frame_bytes), digest, deadline)
        if len(q) >= self.max_count or item.size + sum(p.size for p in q) > self.max_bytes:
            return self._event("queue_full")
        q.append(item)
        return self._event("queued")

    def transmit(self, side):
        """Return one (wire token, frame) at most, until answered or timed out."""
        self.tick()
        q = self.queues[side]
        if not q or q[0].token:
            return None
        now = self.clock()
        if now < self.paused_until[side]:
            return None
        entry = q[0]
        link = self.links[side]
        size = len(entry.frames[entry.index])
        history = self.history[side]
        while history and history[0][0] <= now - 60:
            self.spent[side] -= history.popleft()[1]
        # Ten seconds of nominal link time and at most 256 attempts per rolling minute.
        # Reserve a whole envelope before starting it. Charge each attempt even after errors.
        if not entry.index and (self.spent[side] + entry.size > link.bytes_per_second * 10
                                or len(history) + len(entry.frames) > 256):
            q.popleft()
            self._event("budget_exhausted")
            return None
        if now + sum(map(len, entry.frames[entry.index:])) / link.bytes_per_second >= entry.deadline:
            q.popleft()
            self._event("insufficient_time")
            return None
        history.append((now, size))
        self.spent[side] += size
        self.paused_until[side] = now + size / link.bytes_per_second
        entry.token = secrets.token_hex(16)
        entry.answer_by = self.clock() + self.answer
        return entry.token, entry.frames[entry.index]

    def result(self, side, token, ok):
        self.tick()
        q = self.queues[side]
        if not token or not q or q[0].token != token:
            return self._event("stale_answer")
        entry = q[0]
        if not ok:
            q.popleft()
            return self._event("tx_error")
        entry.index += 1
        entry.token = ""
        if entry.index == len(entry.frames):
            q.popleft()
            return self._event("handed_over")
        return "next_frame"

    def disconnect(self):
        # A partial message or unacknowledged frame cannot be continued on another port session.
        self.generation += 1
        for side in SIDES:
            queue = self.queues[side]
            if queue and queue[0].token:
                self._event("tx_unknown")
                queue.popleft()
            if queue:
                self.stats["queue_discarded"] += len(queue)
                queue.clear()
            if self.rx[side].groups:
                self.stats["partial_discarded"] += len(self.rx[side].groups)
            self.rx[side].groups.clear()
        self._event("port_down")

"""The door of aamio-ollama (programs/ollama/src/aamio_ollama/door.py): the inbox keys nobody listed write to.

Against tests/aamio_door_fake.py, a stand-in for the service that checks a signature and proof of work as the service
does, so what the door seals, signs and works for is checked with the real keys. What the door promises: there is one
door to hand out while the service lets one be opened, and a new one before the old runs out of time or of room; what
is written to a door reaches the worker once; a call that brings nothing is not repeated without a pause; pokes are
asked for by the exact tag with the work the board advises; and no message goes to an address that requires more work
than the operator set, however the address was come by.
"""

import json
import pathlib
import sqlite3
import sys
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from aamio.crypto import Keys, hash_prefix, thread_signing_input, verify
from aamio_door_fake import FakeService, MixedKey
from aamio_ollama import door as door_module
from aamio_ollama.config import parse
from aamio_ollama.door import Door
from aamio_ollama.jobs import Jobs


def until(condition, seconds=10, what="it never happened"):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, what
        time.sleep(0.02)


class Clock:
    def __init__(self):
        self.now = 1_800_000_000

    def __call__(self):
        return self.now


@pytest.fixture
def made(tmp_path, monkeypatch):
    """A door on the stand-in, with what a test may want to look at or change: (door, service, jobs, clock, keys)."""
    monkeypatch.setattr(door_module, "QUIET", 0.05)
    opened = []

    def make(**settings):
        values = {"home": str(tmp_path / "home"), "model": "test:1b", "open": True}
        values.update(settings)
        service = FakeService()
        clock = Clock()
        jobs = Jobs(str(tmp_path / ("jobs-%d.sqlite3" % len(opened))), clock)
        keys = Keys.generate()
        lines = []
        one = Door(parse(values), keys, jobs, lambda: service, clock=clock, log=lines.append, wait=0)
        one.lines = lines
        one.kept = []
        opened.append((one, jobs))
        return one, service, jobs, clock, keys

    yield make
    for one, jobs in opened:
        one.close()
    time.sleep(0.15)
    for one, jobs in opened:
        jobs.close()


def test_a_door_is_opened_for_any_signed_key_with_the_gate_the_settings_say(made):
    door, service, jobs, clock, keys = made()
    address = door.tend()
    assert address is not None and [row["w"] for row in jobs.doors()] == [address]
    ttl, allow, gate = service.opened[0]
    assert ttl == 3600 and allow == ["*"] and gate == {"require": {"per_key": 40, "pow": {"bits": 16}}}
    # While it has time and room it is the one handed out, and no other is opened.
    assert door.tend() == address and len(service.opened) == 1


def test_no_work_is_asked_of_who_writes_when_the_setting_is_nothing(made):
    door, service, jobs, clock, keys = made(open_gate_bits=0)
    door.tend()
    assert service.opened[0][2] == {"require": {"per_key": 40}}


def test_a_new_door_is_opened_before_the_old_has_too_little_time_and_both_are_read(made):
    door, service, jobs, clock, keys = made()
    first = door.tend()
    clock.now += 3600 - 1500 - 1
    assert door.tend() == first
    clock.now += 2
    second = door.tend()
    assert second != first and [row["w"] for row in jobs.doors()] == [first, second]
    until(lambda: {read[0] for read in service.reads} >= {first, second}, what="both doors are read")
    # What is written to the old door still reaches the worker: an address given out is good until it runs out.
    asker = Keys.generate()
    text = "to the old door"
    assert service.post(first, text, asker.public, asker.sign(thread_signing_input(first, text)), work=_work(first, asker, text, 16))[0] == 201
    until(lambda: any(event[:2] == ("message", first) for event in _events(door)), what="the old door is read")


def test_a_new_door_is_opened_when_the_old_has_taken_most_of_what_an_inbox_holds(made):
    door, service, jobs, clock, keys = made()
    first = door.tend()
    jobs.door_read(first, 149, 149)
    assert door.tend() == first
    jobs.door_read(first, 150, 1)
    assert door.tend() != first and len(service.opened) == 2


def test_a_door_that_cannot_be_opened_is_tried_again_later_and_the_old_one_stands_meanwhile(made, monkeypatch):
    door, service, jobs, clock, keys = made()
    first = door.tend()
    clock.now += 3000
    service.open_status = 429
    assert door.tend() == first and len(service.opened) == 2
    # Not tried again at once.
    assert door.tend() == first and len(service.opened) == 2
    monkeypatch.setattr(door_module, "BUSY", 0)
    door.retry_at = 0
    service.open_status = None
    assert door.tend() != first and len(service.opened) == 3


def test_with_no_door_and_none_to_be_had_there_is_no_address(made):
    door, service, jobs, clock, keys = made()
    service.open_status = 0
    assert door.tend() is None and jobs.doors() == []


def _work(w, keys, text, bits):
    from aamio import gate

    return gate.solve(w, keys.public, text, bits)


def _events(door):
    """Every event the door has handed over so far, kept on the door, since events() hands each over once."""
    door.kept.extend(door.events())
    return door.kept


def test_what_is_written_to_the_door_reaches_the_worker_once_and_the_read_goes_on_from_it(made):
    door, service, jobs, clock, keys = made()
    address = door.tend()
    asker = Keys.generate()
    for text in ("one", "two"):
        assert service.post(address, text, asker.public, asker.sign(thread_signing_input(address, text)), work=_work(address, asker, text, 16))[0] == 201
    until(lambda: len([event for event in _events(door) if event[0] == "message"]) == 2, what="two messages")
    messages = [event[2] for event in _events(door) if event[0] == "message"]
    assert [message["body"] for message in messages] == ["one", "two"] and all(message["verified"] and message["from"] == asker.public for message in messages)
    # The next read asks for what comes after the second, so neither is handed over again.
    until(lambda: any(read == (address, 2, 0) for read in service.reads), what="a read past the second message")
    time.sleep(0.2)
    assert len([event for event in _events(door) if event[0] == "message"]) == 2


def test_a_door_the_service_no_longer_has_is_said_gone_and_no_longer_read(made):
    door, service, jobs, clock, keys = made()
    address = door.tend()
    until(lambda: service.reads, what="a first read")
    service.close(address)
    until(lambda: any(event[:2] == ("gone", address) for event in _events(door)), what="gone")
    time.sleep(0.2)
    reads = len(service.reads)
    time.sleep(0.3)
    assert len(service.reads) == reads


def test_a_call_that_brings_nothing_is_not_made_again_without_a_pause(made, monkeypatch):
    monkeypatch.setattr(door_module, "QUIET", 0.25)
    door, service, jobs, clock, keys = made()
    door.tend()
    time.sleep(1.0)
    # The stand-in answers at once, as a service that holds no call would: four or five in a second, not thousands.
    assert 2 <= len(service.reads) <= 6, len(service.reads)


def test_a_service_that_does_not_answer_is_asked_again_with_a_pause_that_grows(made, monkeypatch):
    monkeypatch.setattr(door_module, "RETRY", (0.2, 5))
    door, service, jobs, clock, keys = made()
    service.read_status = 0
    door.tend()
    time.sleep(0.7)
    # Once at the start, once after the first pause, and then the long one.
    assert len(service.reads) == 2, len(service.reads)


def test_pokes_are_asked_for_by_this_key_s_own_tag_with_the_work_the_board_advises(made):
    door, service, jobs, clock, keys = made(poke=True)
    jobs.kept("poke_cursor", 1001)
    asker = Keys.generate()
    prefix = hash_prefix(keys.public)
    old = service.poke(prefix, asker.public, "a" * 20)
    door.open()
    until(lambda: service.finds, what="a first find")
    assert service.finds[0] == {"tags": ["poke." + prefix], "after": 1001, "wait": 0, "min_work_bits": 16}
    new = service.poke(prefix, asker.public, "b" * 20)
    service.poke(prefix, asker.public, "c" * 20, work_bits=0)
    service.poke("0" * 8, asker.public, "d" * 20)
    until(lambda: any(event[0] == "poke" for event in _events(door)), what="a poke")
    time.sleep(0.2)
    pokes = [event[1] for event in _events(door) if event[0] == "poke"]
    # The one before the cursor is not handed over again, nor the one without work, nor the one for another key.
    assert [post["id"] for post in pokes] == [new["id"]] and old["id"] != new["id"]
    until(lambda: service.finds[-1]["after"] >= new["seq"], what="the cursor follows the board")


def test_pokes_are_not_asked_for_when_the_setting_is_off(made):
    door, service, jobs, clock, keys = made()
    door.open()
    time.sleep(0.3)
    assert service.finds == [] and service.described == 0


def test_a_board_that_refuses_the_filter_is_asked_again_what_it_advises(made, monkeypatch):
    monkeypatch.setattr(door_module, "RETRY", (0.05, 0.05))
    door, service, jobs, clock, keys = made(poke=True)
    door.open()
    until(lambda: service.finds, what="a first find")
    service.advised = 12
    until(lambda: service.finds[-1]["min_work_bits"] == 12, what="the new advice is asked for and used")
    assert service.described >= 2


def test_a_message_is_sealed_to_the_key_signed_and_carries_the_work_the_address_requires(made):
    door, service, jobs, clock, keys = made()
    asker = Keys.generate()
    address = service.inbox({"require": {"pow": {"bits": 16}, "per_key": 50}})
    outcome, detail = door.send(address, asker.public, {"text": "Fire.", "re": "0" * 64})
    assert (outcome, detail) == ("stored", "m1")
    message = service.messages(address)[0]
    # The stand-in stored it only because the signature and the work held, as the service does.
    assert message["verified"] and message["from"] == keys.public and message["sealed"]
    assert json.loads(asker.open(keys.public, message["body"]).decode("utf-8")) == {"text": "Fire.", "re": "0" * 64}
    with pytest.raises(Exception):
        Keys.generate().open(keys.public, message["body"])


@pytest.mark.parametrize("instance", [True, False])
def test_a_greeting_or_answer_only_goes_to_the_inbox_whose_gate_was_read(made, instance):
    door, service, jobs, clock, keys = made()
    address = service.inbox()
    gate = service.gate_timed

    def replaced(w):
        answer = gate(w)
        if instance:
            service.inboxes[w]["instance"] = service.instance()
            return answer
        service.close(w, 404)
        return tuple(answer)

    service.gate_timed = replaced
    outcome, detail = door.send(address, Keys.generate().public, {"text": "Fire."})
    assert outcome == "gone" and "412" in detail
    assert service.messages(address) == []


def test_a_success_status_with_an_unreadable_gate_defers_the_answer(made):
    door, service, jobs, clock, keys = made()
    address = service.inbox()
    service.gate_timed = lambda w: (200, None, 60)
    outcome, detail = door.send(address, Keys.generate().public, {"text": "Fire."})
    assert outcome == "later" and "gate" in detail
    assert service.messages(address) == []


def test_no_message_goes_to_an_address_that_requires_more_work_than_the_operator_set(made):
    door, service, jobs, clock, keys = made(open_work_bits=16)
    asker = Keys.generate()
    address = service.inbox({"require": {"pow": {"bits": 17}}})
    began = time.monotonic()
    outcome, detail = door.send(address, asker.public, {"text": "Fire."})
    assert outcome == "refused" and "requires 17 bits" in detail and "at most 16" in detail
    assert service.messages(address) == [] and time.monotonic() - began < 1
    # At exactly what was set, it goes.
    level = service.inbox({"require": {"pow": {"bits": 16}}})
    assert door.send(level, asker.public, {"text": "Fire."})[0] == "stored"


def test_with_the_setting_at_nothing_no_work_is_done_for_anyone(made):
    door, service, jobs, clock, keys = made(open_work_bits=0)
    asker = Keys.generate()
    assert door.send(service.inbox({"require": {"pow": {"bits": 1}}}), asker.public, {"text": "Fire."})[0] == "refused"
    assert door.send(service.inbox({}), asker.public, {"text": "Fire."})[0] == "stored"


def test_work_an_address_only_advises_is_left_undone_when_it_is_more_than_was_set(made):
    door, service, jobs, clock, keys = made(open_work_bits=8)
    asker = Keys.generate()
    address = service.inbox({"advise": {"pow": {"bits": 16}}})
    assert door.send(address, asker.public, {"text": "Fire."})[0] == "stored"


def test_work_that_is_not_found_in_its_time_is_not_waited_for(made, monkeypatch):
    monkeypatch.setattr(door_module, "WORK_SECONDS", 0)
    door, service, jobs, clock, keys = made(open_work_bits=24)
    asker = Keys.generate()
    address = service.inbox({"require": {"pow": {"bits": 24}}})
    began = time.monotonic()
    outcome, detail = door.send(address, asker.public, {"text": "Fire."})
    assert outcome == "refused" and "were not found" in detail and time.monotonic() - began < 5 and service.messages(address) == []


@pytest.mark.parametrize("fault, outcome", [
    (("gate_status", 404), "gone"),
    (("gate_status", 410), "gone"),
    (("gate_status", 500), "later"),
    (("gate_status", 0), "later"),
    (("post_status", 0), "unknown"),
    (("post_status", 429), "later"),
    (("post_status", 503), "unknown"),
    (("post_status", 502), "unknown"),
    (("gate_status", 503), "later"),
    (("gate_status", 0), "later"),
    (("gate_status", 410), "gone"),
    (("post_status", 410), "gone"),
    (("post_status", 428), "refused"),
    (("post_status", 403), "refused"),
])
def test_how_a_send_ends_says_whether_anything_may_have_gone(made, fault, outcome):
    door, service, jobs, clock, keys = made()
    asker = Keys.generate()
    address = service.inbox({})
    setattr(service, *fault)
    assert door.send(address, asker.public, {"text": "Fire."})[0] == outcome


def test_a_gate_with_a_condition_this_client_does_not_know_stops_the_send(made):
    door, service, jobs, clock, keys = made()
    asker = Keys.generate()
    address = service.inbox({"require": {"something_new": {"n": 1}}})
    outcome, detail = door.send(address, asker.public, {"text": "Fire."})
    assert outcome == "refused" and detail.startswith("gate:") and service.messages(address) == []


def test_a_read_that_fails_in_a_way_nobody_foresaw_is_said_and_taken_up_again_where_it_was(made, monkeypatch):
    """A door nobody reads looks open and answers nothing, so the thread that reads it does not end on an error."""
    monkeypatch.setattr(door_module, "RETRY", (0.05, 0.05))
    door, service, jobs, clock, keys = made()
    address = door.tend()
    asker = Keys.generate()

    def write(text):
        assert service.post(address, text, asker.public, asker.sign(thread_signing_input(address, text)), work=_work(address, asker, text, 16))[0] == 201

    write("one")
    until(lambda: any(event[0] == "message" for event in _events(door)), what="the first message")
    real, broken = service.read, []

    def breaks_once(*args, **more):
        if not broken:
            broken.append(args)
            raise RuntimeError("something nobody foresaw")
        return real(*args, **more)

    monkeypatch.setattr(service, "read", breaks_once)
    until(lambda: broken, what="the read fails")
    write("two")
    until(lambda: len([event for event in _events(door) if event[0] == "message"]) >= 2, what="the second message, after the failure")
    time.sleep(0.2)
    # The first is not handed over again: the read goes on from where it was.
    assert [event[2]["body"] for event in _events(door) if event[0] == "message"] == ["one", "two"]
    assert any("reading the door %s failed with RuntimeError" % address in line for line in door.lines)


def test_asking_for_pokes_is_taken_up_again_after_a_failure_nobody_foresaw(made, monkeypatch):
    monkeypatch.setattr(door_module, "RETRY", (0.05, 0.05))
    door, service, jobs, clock, keys = made(poke=True)
    real, broken = service.board_find, []

    def breaks_once(*args, **more):
        if not broken:
            broken.append(args)
            raise RuntimeError("something nobody foresaw")
        return real(*args, **more)

    monkeypatch.setattr(service, "board_find", breaks_once)
    door.open()
    until(lambda: broken, what="the find fails")
    post = service.poke(hash_prefix(keys.public), Keys.generate().public, "b" * 20)
    until(lambda: any(event[0] == "poke" for event in _events(door)), what="the poke, after the failure")
    assert [event[1]["id"] for event in _events(door) if event[0] == "poke"] == [post["id"]]
    assert any("asking the board for pokes failed with RuntimeError" in line for line in door.lines)


def test_no_more_doors_are_opened_than_are_read_at_once_however_fast_they_fill(made, monkeypatch):
    monkeypatch.setattr(door_module, "MOST_DOORS", 3)
    door, service, jobs, clock, keys = made()
    seen = []
    for _ in range(5):
        address = door.tend()
        seen.append(address)
        jobs.door_read(address, 150, 150)
    # Three doors, each filled in turn, and the fourth and fifth time the newest is what there is.
    assert len(set(seen)) == 3 and seen[2] == seen[3] == seen[4] and len(service.opened) == 3
    # When the oldest has run out, there is room for a new one.
    clock.now += 3601
    assert door.tend() not in seen

def test_a_key_that_signs_and_that_nothing_can_be_sealed_to_is_refused_before_the_service_is_asked_anything(made):
    """A stranger can make such a key, and the service takes what it signs. Sealing to it raises in libsodium, and
    what came of that was a turn that failed at every try (found 5 December 2026, before 0.2.0 went out)."""
    door, service, jobs, clock, keys = made()
    odd = MixedKey()
    # It is what it is said to be: its signature holds, and nothing seals to it.
    assert verify(odd.public, "a poke", odd.sign("a poke"))
    with pytest.raises(Exception):
        keys.seal(odd.public, b"x")
    address = service.inbox({})
    asked = []
    real = service.gate_timed
    service.gate_timed = lambda w: asked.append(w) or real(w)
    outcome, detail = door.send(address, odd.public, {"text": "Fire."})
    assert outcome == "refused" and detail.startswith("seal: the message could not be sealed to this key")
    assert asked == [] and service.messages(address) == []


def test_a_gate_that_cannot_be_planned_for_is_a_refusal_and_never_an_error(made, monkeypatch):
    door, service, jobs, clock, keys = made()
    address = service.inbox({"require": {"pow": {"bits": 4}}})

    def breaks(*args):
        raise KeyError("bits")

    monkeypatch.setattr(door_module.aamio_gate, "plan", breaks)
    outcome, detail = door.send(address, Keys.generate().public, {"text": "Fire."})
    assert (outcome, detail) == ("refused", "gate: it could not be planned for (KeyError)") and service.messages(address) == []


def test_a_door_that_could_not_be_written_down_is_taken_down_again_and_the_next_is_opened_in_a_while(made, monkeypatch):
    """A door the queue does not know is one nobody reads. Left standing, there was one more of them at every turn
    for as long as the disk was full."""
    door, service, jobs, clock, keys = made()
    real = jobs.door_add
    failed = []

    def breaks_once(w, read_key, expire_at):
        if not failed:
            failed.append(w)
            raise sqlite3.OperationalError("database or disk is full")
        return real(w, read_key, expire_at)

    monkeypatch.setattr(jobs, "door_add", breaks_once)
    with pytest.raises(sqlite3.OperationalError):
        door.tend()
    assert service.deleted == failed and len(failed) == 1 and jobs.doors() == [] and not door.lines
    # Not at the next turn: in a while.
    assert door.tend() is None and len(service.opened) == 1
    door.retry_at = 0
    again = door.tend()
    assert again is not None and again != failed[0] and [row["w"] for row in jobs.doors()] == [again] and len(service.opened) == 2


def test_the_board_pokes_are_asked_for_at_is_named_when_the_service_is_not_the_public_one(tmp_path, monkeypatch):
    """The board is named apart from the service. With a service of one's own and no board named, the client's board is
    the public one: a partner there looked for its pokes on the public board, and answered them with a door on a
    service nobody on that board could reach (a review of 5 December 2026)."""
    monkeypatch.delenv("AAMIO_BOARD", raising=False)
    plain = parse({"home": str(tmp_path / "home"), "model": "test:1b", "open": True, "poke": True})
    assert door_module.board_for(plain, "https://aamio.at/") == ("https://board.aamio.at", None)
    board, problem = door_module.board_for(plain, "http://127.0.0.1:9/")
    assert board is None and "with the service at http://127.0.0.1:9 the board must be named too" in problem
    monkeypatch.setenv("AAMIO_BOARD", "http://127.0.0.1:10/")
    assert door_module.board_for(plain, "http://127.0.0.1:9") == ("http://127.0.0.1:10", None)
    named = parse({"home": str(tmp_path / "home"), "model": "test:1b", "open": True, "poke": True, "board": "https://board.example/"})
    assert named.board == "https://board.example/" and door_module.board_for(named, "http://127.0.0.1:9") == ("https://board.example", None)


def test_a_send_that_fails_while_the_message_goes_may_have_arrived(made, monkeypatch):
    door, service, jobs, clock, keys = made()
    address = service.inbox({})
    real = service.post

    def breaks_on_the_way_back(*args, **more):
        real(*args, **more)
        raise ConnectionResetError("the connection was reset")

    monkeypatch.setattr(service, "post", breaks_on_the_way_back)
    outcome, detail = door.send(address, Keys.generate().public, {"text": "Fire."})
    assert (outcome, detail) == ("unknown", "the send failed with ConnectionResetError after the message may have gone")
    assert len(service.messages(address)) == 1

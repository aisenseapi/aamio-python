"""A file of the home replaced while another program holds it for a moment (a review of 7 December 2026).

Windows refuses a rename over a file another program holds, and a sync client such as Dropbox opens a file the moment it
changes: inside a Dropbox folder between a fifth and a half of the writes of state.json were refused, each for under a
second. A read whose write was refused handed its messages over with unsaved, and a reply_to it had learned was gone when
its process ended, so the answer to it said unknown_address. The replace is tried again on Windows for up to two seconds.
"""

import json
import os

import pytest

from aamio import carry, carry_state
from aamio import storage
from aamio import wake_bridge
from aamio.carry import CarryRefused
from aamio.crypto import Keys
from aamio.runtime import Runtime

CARRY_A, CARRY_B = Keys(bytes(range(32))), Keys(bytes(range(32, 64)))
CARRY_T = 1_794_700_000
ONE_WAY = carry_state.profile(challenge=False, accept_unchallenged=True, mode="readable")


def held(times, refused=None):
    """os.replace refusing its first TIMES calls as a file held by another program is refused, then the real one."""
    real = os.replace
    calls = []

    def replace(source, target, *args, **kwargs):
        calls.append(os.path.basename(str(target)))
        if refused is not None and os.path.basename(str(target)) != refused:
            return real(source, target, *args, **kwargs)
        if len([name for name in calls if refused is None or name == refused]) <= times:
            raise PermissionError(13, "Access is denied", str(target))
        return real(source, target, *args, **kwargs)

    return replace, calls


class Seen:
    """A module as storage sees it, with some of its functions put in place of the real ones; every other caller in
    the process keeps the real module."""

    def __init__(self, module, **instead):
        self.module, self.instead = module, instead

    def __getattr__(self, name):
        return self.instead[name] if name in self.instead else getattr(self.module, name)


def as_on_windows(patched, replace):
    """Storage as Windows sees a held file, for the replace alone: its pauses are recorded, not slept. Only storage's
    own sleep and rename are swapped: swapped for the whole process, another thread's sleeps were counted and spun,
    69 for 2, when the release checks ran at once (7 December 2026)."""
    slept = []
    patched.setattr(storage, "is_windows", lambda: True)
    patched.setattr(storage, "time", Seen(storage.time, sleep=slept.append))
    patched.setattr(storage, "os", Seen(storage.os, replace=replace))
    return slept


def test_a_replace_held_for_a_moment_on_windows_is_tried_again(tmp_path, monkeypatch):
    source, target = tmp_path / "state.json.tmp", tmp_path / "state.json"
    source.write_text("new", encoding="utf-8")
    target.write_text("old", encoding="utf-8")
    replace, calls = held(3)
    with monkeypatch.context() as patched:
        slept = as_on_windows(patched, replace)
        storage.replace(str(source), str(target))
    assert target.read_text(encoding="utf-8") == "new" and not source.exists()
    assert len(calls) == 4 and slept.count(storage.REPLACE_PAUSE) == 3


def test_a_replace_held_past_two_seconds_is_refused_as_before(tmp_path, monkeypatch):
    source, target = tmp_path / "state.json.tmp", tmp_path / "state.json"
    source.write_text("new", encoding="utf-8")
    target.write_text("old", encoding="utf-8")
    replace, calls = held(10 ** 6)
    with monkeypatch.context() as patched:
        slept = as_on_windows(patched, replace)
        with pytest.raises(PermissionError):
            storage.replace(str(source), str(target))
    assert len(calls) == storage.REPLACE_TRIES and slept.count(storage.REPLACE_PAUSE) == storage.REPLACE_TRIES - 1
    assert storage.REPLACE_TRIES * storage.REPLACE_PAUSE == pytest.approx(2.0)
    assert target.read_text(encoding="utf-8") == "old"


def test_elsewhere_a_refused_replace_is_said_at_once(tmp_path, monkeypatch):
    # On POSIX a refused rename is a fact about the folder, not a program holding the file for a moment.
    replace, calls = held(1)
    with monkeypatch.context() as patched:
        slept = as_on_windows(patched, replace)
        patched.setattr(storage, "is_windows", lambda: False)
        with pytest.raises(PermissionError):
            storage.replace(str(tmp_path / "a.tmp"), str(tmp_path / "a"))
    assert len(calls) == 1 and slept.count(storage.REPLACE_PAUSE) == 0


def test_other_errors_are_not_tried_again(tmp_path, monkeypatch):
    calls = []

    def full(source, target):
        calls.append(target)
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patched:
        slept = as_on_windows(patched, full)
        with pytest.raises(OSError) as raised:
            storage.replace(str(tmp_path / "a.tmp"), str(tmp_path / "a"))
    assert raised.value.errno == 28 and len(calls) == 1 and slept.count(storage.REPLACE_PAUSE) == 0


def test_a_read_whose_state_was_held_for_a_moment_writes_it_down(tmp_path, monkeypatch):
    # The home's own writes go through it: state.json held twice is written on the third try, and nothing says unsaved.
    runtime = Runtime(home=str(tmp_path / "home"), host="https://fake.test", archive=False)
    try:
        replace, calls = held(2, refused="state.json")
        runtime.tags = ["after-the-hold"]
        with monkeypatch.context() as patched:
            slept = as_on_windows(patched, replace)
            runtime.save_state()
        with open(os.path.join(runtime.home, "state.json"), encoding="utf-8") as handle:
            assert json.load(handle)["tags"] == ["after-the-hold"]
        assert calls.count("state.json") == 3 and slept.count(storage.REPLACE_PAUSE) == 2
        assert [name for name in os.listdir(runtime.home) if name.endswith(".tmp")] == []
        assert [note for note in runtime.attention_taken() if note["state"] == "unsaved"] == []
    finally:
        runtime.close()


def test_the_grant_file_held_for_a_moment_is_written(tmp_path, monkeypatch):
    bridge = wake_bridge.WakeBridge(runtime=None)
    bridge.start()
    try:
        bridge.allow(["p1"])
        replace, calls = held(2, refused="aamio-wake-grant.json")
        path = tmp_path / "aamio-wake-grant.json"
        with monkeypatch.context() as patched:
            slept = as_on_windows(patched, replace)
            bridge.write_grant(path, str(tmp_path))
        assert json.loads(path.read_text(encoding="utf-8"))["post_ids"] == ["p1"]
        assert calls.count("aamio-wake-grant.json") == 3 and slept.count(storage.REPLACE_PAUSE) == 2
        assert [name for name in os.listdir(tmp_path) if name.endswith(".tmp")] == []
    finally:
        bridge.close()


def carried():
    return carry.write(CARRY_A, CARRY_B.public_raw, carry.READABLE, carry.MESSAGE, 0, bytes(8), 1, CARRY_T + 300, b"hei")


def test_the_carry_state_held_for_a_moment_is_written_and_its_receipt_goes_out(tmp_path, monkeypatch):
    # carry.json is a file of the home as the others are (a review of 14 December 2026). It was replaced with one try:
    # a program that held it for a moment ended the command that asked with carry_storage_failed, and that process
    # took and sent nothing more over any transport.
    path = tmp_path / "transports" / "carry.json"
    receiver = carry_state.CarryState(CARRY_B, str(path))
    replace, calls = held(2, refused="carry.json")
    with monkeypatch.context() as patched:
        slept = as_on_windows(patched, replace)
        result, receipt, _ = receiver.deliver(carried(), [CARRY_A.public_raw], ONE_WAY, 0, CARRY_T)
    assert result == "accepted" and receipt is not None
    assert calls.count("carry.json") >= 3 and slept.count(storage.REPLACE_PAUSE) == 2
    assert [name for name in os.listdir(path.parent) if name.endswith(".tmp")] == []
    # The state goes on, and what a restart reads is what was answered: a copy gets the same receipt.
    assert receiver.deliver(carried(), [CARRY_A.public_raw], ONE_WAY, 0, CARRY_T)[:2] == ("duplicate", receipt)
    assert carry_state.CarryState(CARRY_B, str(path)).deliver(carried(), [CARRY_A.public_raw], ONE_WAY, 0, CARRY_T)[:2] == ("duplicate", receipt)


def test_a_carry_state_held_past_two_seconds_is_refused_as_before(tmp_path, monkeypatch):
    path = tmp_path / "transports" / "carry.json"
    receiver = carry_state.CarryState(CARRY_B, str(path))
    replace, calls = held(10 ** 6, refused="carry.json")
    with monkeypatch.context() as patched:
        slept = as_on_windows(patched, replace)
        with pytest.raises(CarryRefused) as refused:
            receiver.deliver(carried(), [CARRY_A.public_raw], ONE_WAY, 0, CARRY_T)
    assert refused.value.code == "carry_storage_failed"
    assert calls.count("carry.json") == storage.REPLACE_TRIES and slept.count(storage.REPLACE_PAUSE) == storage.REPLACE_TRIES - 1
    # No receipt for what was not kept, and nothing more from this state until a restart has read the file again.
    with pytest.raises(CarryRefused) as after:
        receiver.deliver(carried(), [CARRY_A.public_raw], ONE_WAY, 0, CARRY_T)
    assert after.value.code == "carry_storage_failed"
    result, receipt, _ = carry_state.CarryState(CARRY_B, str(path)).deliver(carried(), [CARRY_A.public_raw], ONE_WAY, 0, CARRY_T)
    assert result == "accepted" and receipt is not None


def test_elsewhere_a_carry_state_that_is_refused_is_said_at_once(tmp_path, monkeypatch):
    receiver = carry_state.CarryState(CARRY_B, str(tmp_path / "transports" / "carry.json"))
    replace, calls = held(1, refused="carry.json")
    with monkeypatch.context() as patched:
        slept = as_on_windows(patched, replace)
        patched.setattr(storage, "is_windows", lambda: False)
        with pytest.raises(CarryRefused) as refused:
            receiver.deliver(carried(), [CARRY_A.public_raw], ONE_WAY, 0, CARRY_T)
    assert refused.value.code == "carry_storage_failed"
    assert calls.count("carry.json") == 1 and slept.count(storage.REPLACE_PAUSE) == 0


def test_an_archive_file_held_for_a_moment_is_tidied(tmp_path, monkeypatch):
    # The archive is rewritten beside itself and renamed over when it is tidied: the same replace, with the same wait.
    folder = tmp_path / "home" / "archive"
    folder.mkdir(parents=True)
    now = 1_800_000_000
    lines = [{"kind": "received", "at": now - 40 * 86400, "n": "old"}, {"kind": "received", "at": now - 86400, "n": "new"}]
    (folder / "inbox.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    replace, calls = held(2, refused="inbox.jsonl")
    with monkeypatch.context() as patched:
        slept = as_on_windows(patched, replace)
        result = storage.prune(str(tmp_path / "home"), storage.parse_policy("days:30"), now=now)
    kept = [json.loads(line)["n"] for line in (folder / "inbox.jsonl").read_text(encoding="utf-8").splitlines()]
    assert result["removed"] == 1 and kept == ["new"]
    assert calls.count("inbox.jsonl") == 3 and slept.count(storage.REPLACE_PAUSE) == 2
    assert [name for name in os.listdir(folder) if name.endswith(".tmp")] == []

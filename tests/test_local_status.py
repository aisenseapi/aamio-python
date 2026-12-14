"""Read-only snapshots while the listener owns the home. No external services."""

import errno
import json
import os
from pathlib import Path
import stat
import threading
import time

import pytest

from aamio import cli
from aamio import local_status as status
from aamio.runtime import Runtime
from aamio.wake import WakeQueue
from test_poke_contact import Board
from test_replace_held import Seen, as_on_windows, held


@pytest.fixture
def owner(tmp_path):
    rt = Runtime(home=str(tmp_path / "watch"), host="https://fake.test", archive=False)
    rt.client = Board().client()
    try:
        yield rt
    finally:
        rt.release()


def test_status_does_not_load_addons_or_create_a_home(tmp_path, monkeypatch, capsys):
    home = tmp_path / "new"
    monkeypatch.setattr(cli.addons, "loaded", lambda: pytest.fail("loaded add-ons"))
    monkeypatch.setattr(cli, "Runtime", lambda *a, **k: pytest.fail("took home lock"))
    assert cli.main(["--home", str(home), "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"state": "unknown", "reason": "no_snapshot"}
    assert not home.exists()


@pytest.mark.parametrize("n", [0, 100])
def test_listener_takes_one_board_page_and_one_poke_with_or_without_observers(owner, monkeypatch, tmp_path, capsys, n):
    service = owner.client.service
    sender = Runtime(home=str(tmp_path / "other"), host="https://fake.test", archive=False)
    sender.client = service.client()
    try:
        sent = sender.poke_send(to=owner.keys.hash[:8], text="untrusted message")
    finally:
        sender.release()
    calls = []
    stop = threading.Event()
    ready = threading.Event()
    original = owner.client.board_watch

    def watch(*args):
        calls.append("watch")
        return original(*args)

    def failed(*a, **kw):
        calls.append("unexpected")
        raise AssertionError("unexpected side effect")

    def stream(signal, on_poke):
        assert owner.pokes.read_once()[0] == 200
        ready.set()
        assert signal.wait(15)
        return ("stopped",)

    monkeypatch.setattr(owner.client, "board_watch", watch)
    monkeypatch.setattr(owner.pokes, "_stream_once", stream)
    for name in ("presence_put", "open_thread", "post", "board_post"):
        monkeypatch.setattr(owner.client, name, failed)
    monkeypatch.setattr(owner, "transport_service", failed)
    listener = threading.Thread(target=owner.pokes.run, args=(stop,), daemon=True)
    listener.start()
    try:
        assert ready.wait(5)
        if n:
            monitor = status.Monitor(owner)
            monitor.start()
            for _ in range(n):
                assert cli.main(["--home", owner.home, "status", "--json"]) == 0
                row = json.loads(capsys.readouterr().out)
                assert row["state"] == "current" and row["presence"] == "off"
                assert row["listeners"] == {"board": "listening", "lan": "off"}
                assert row["pokes"] == {"live": 1, "unanswered": 1}
                assert row["carry"] is None and row["wake"] is None and "files" not in row
                assert all(word not in json.dumps(row) for word in (sent["inbox"], "untrusted message", sender.keys.public, owner.home))
            if os.name != "nt":
                assert (Path(owner.home) / status.FILE).stat().st_mode & 0o077 == 0
        assert calls == ["watch"] and owner.channels == {} and service.stored == []
        assert [one["id"] for one in owner.pokes_taken()] == [sent["post"]["id"]]
    finally:
        stop.set()
        listener.join(3)
    assert not listener.is_alive()


def test_stale_clock_restart_and_close(owner, monkeypatch):
    monitor = status.Monitor(owner)
    monitor.start()
    first = status.read_status(owner.home)
    assert first["sequence"] == 1 and first["owner"] == "running"
    with monkeypatch.context() as patch:
        patch.setattr(status.time, "time", lambda: first["observed_at"] - 10)
        bad = status.read_status(owner.home)
        assert bad["reason"] == "clock_changed" and "pokes" not in bad
        patch.setattr(status.time, "time", lambda: first["observed_at"] + 30)
        patch.setattr(status, "_steady", lambda: first["steady_s"] + 30)
        stale = status.read_status(owner.home)
        assert stale["state"] == "unknown" and stale["reason"] == "stale" and "outbox" not in stale
    owner.release()
    assert status.read_status(owner.home)["state"] == "stopped"
    fresh = Runtime(home=owner.home, host="https://fake.test", archive=False)
    try:
        status.Monitor(fresh).start()
        monitor.sample()  # a sample from the old owner cannot replace the new generation
        row = status.read_status(owner.home)
        assert row["state"] == "current" and row["generation"] != first["generation"] and row["sequence"] == 1
    finally:
        fresh.release()


def test_change_and_heartbeat_without_touching_a_transport(owner, monkeypatch):
    service = owner.transport_service()
    monkeypatch.setattr(service, "carry", lambda: pytest.fail("initialized an unused transport"))
    monitor = status.Monitor(owner)
    monitor.sample()
    monitor.sample()
    assert status.read_status(owner.home)["sequence"] == 1
    owner.pokes.running = True
    owner.pokes.retrying = True
    monitor.sample()
    row = status.read_status(owner.home)
    assert row["sequence"] == 2 and row["listeners"]["board"] == "retrying"
    assert row["transports"] == {"up": 0, "down": 0} and row["carry"] is None
    monitor.written -= 11
    monitor.sample()
    assert status.read_status(owner.home)["sequence"] == 3


def test_queued_wake_is_separate_from_delivery_and_never_shows_text(owner):
    queue = WakeQueue(Path(owner.home) / "wake.sqlite3", namespace="test")
    queue.prepare("worker", [{"id": "id", "hash_prefix": "12345678", "places": ["open"], "expire_at": int(time.time()) + 60}])
    queue.saved("worker", ["id"])
    request = queue.claim_webhook("worker")
    monitor = status.Monitor(owner)
    monitor.sample()
    assert status.read_status(owner.home)["wake"] == {"active": 1, "uncertain": 0}
    queue.submit_uncertain(request, "confidential")
    monitor.sample()
    snapshot = status.read_status(owner.home)
    assert snapshot["wake"] == {"active": 0, "uncertain": 1}
    assert snapshot["outbox"] == {"pending": 0, "unknown": 0}
    assert "confidential" not in (Path(owner.home) / status.FILE).read_text(encoding="utf-8")


def test_corrupt_or_extended_status_reports_no_payload(owner):
    monitor = status.Monitor(owner)
    monitor.sample()
    path = Path(owner.home) / status.FILE
    row = json.loads(path.read_text(encoding="utf-8"))
    for value in [None, dict(row, body="untrusted"), dict(row, wake={"active": "words", "uncertain": 0}),
                  dict(row, listeners={"board": "listening", "lan": "off", "scope": "sensitive"}), dict(row, version=2)]:
        path.write_text(json.dumps(value), encoding="utf-8")
        assert status.read_status(owner.home) == {"state": "unknown", "reason": "unreadable"}
    (Path(owner.home) / "wake.sqlite3").write_bytes(b"invalid database")
    assert status.observe(owner)["wake"] == "error"


@pytest.mark.parametrize("command", [["serve"], ["poke", "watch"], ["poke", "wake", "run"],
                                   ["poke", "hear", "--bind", "127.0.0.1"]])
def test_cli_attaches_monitor_only_on_request_and_closes_it(tmp_path, monkeypatch, command):
    home = str(tmp_path / "temporary")
    seen = []

    def pretend_run(args, rt):
        seen.append(status.read_status(rt.home))
        return 0

    monkeypatch.setattr(cli, "run", pretend_run)
    assert cli.main(["--home", home, *command]) == 0
    assert seen[0]["reason"] == "no_snapshot"
    assert cli.main(["--home", home, *command, "--monitor"]) == 0
    assert seen[1]["state"] == "current"
    assert seen[1]["listeners"]["lan"] == ("requested" if "hear" in command else "off")
    assert status.read_status(home)["state"] == "stopped"


def test_write_failure_is_not_a_listener_failure(owner, monkeypatch):
    monitor = status.Monitor(owner)

    def full(*a, **how):
        raise OSError("simulated full disk")

    with monkeypatch.context() as m:
        m.setattr(owner, "_save_json", full)
        monitor.sample()
        assert monitor.failed and status.read_status(owner.home)["state"] == "unknown"
    monitor.sample()
    assert not monitor.failed and status.read_status(owner.home)["state"] == "current"


def test_stopped_survives_clock_reset_but_not_malformed_snapshot(owner, monkeypatch):
    monitor = status.Monitor(owner)
    monitor.sample()
    monitor.close()
    path = Path(owner.home) / status.FILE
    row = json.loads(path.read_bytes())
    with monkeypatch.context() as patch:
        patch.setattr(status, "_steady", lambda: 0)
        patch.setattr(status.time, "time", lambda: 0)
        result = status.read_status(owner.home)
        assert result == {"state": "stopped", **{k: row[k] for k in ("generation", "sequence", "observed_at")}}
        path.write_text(json.dumps(dict(row, presence="private")), encoding="utf-8")
        assert status.read_status(owner.home) == {"state": "unknown", "reason": "unreadable"}


def test_duplicate_keys_rejected_at_every_depth_even_when_equal(owner):
    monitor = status.Monitor(owner)
    monitor.sent("lan", "confirmed", 250, 7)
    monitor.sample()
    path = Path(owner.home) / status.FILE
    valid = json.dumps(json.loads(path.read_bytes()))
    for before, replacement in [
        ('"version":', '"version": 2, "version":'),
        ('"board":', r'"bo\u0061rd": "off", "board":'),
        ('"pending":', '"pending": 0, "pending":'),
        ('"lan": {', '"lan": {"text":"private"}, "lan": {'),
        ('"bytes":', '"bytes": 250, "bytes":'),
    ]:
        assert before in valid
        path.write_text(valid.replace(before, replacement, 1), encoding="utf-8")
        assert status.read_status(owner.home) == {"state": "unknown", "reason": "unreadable"}


def test_counter_bounds_distinguish_metadata_from_send_counters(owner):
    monitor = status.Monitor(owner)
    monitor.sent("lan", "confirmed", 2**63 - 1, 7)
    monitor.sample()
    path = Path(owner.home) / status.FILE
    row = json.loads(path.read_bytes())
    for group, field, maximum in [(None, "sequence", 2**53-1), (None, "observed_at", 2**53-1),
                                  (None, "steady_s", 2**53-1), ("outbox", "pending", 2**53-1),
                                  ("sends", "bytes", 2**63-1)]:
        target = row["sends"]["lan"] if group == "sends" else row[group] if group else row
        old = target[field]
        target[field] = maximum
        assert status._valid(row)
        target[field] += 1
        path.write_text(json.dumps(row), encoding="utf-8")
        assert status.read_status(owner.home) == {"state": "unknown", "reason": "unreadable"}
        target[field] = old


@pytest.mark.parametrize("windows,failures,attempts", [(True, 9, 10), (True, 10, 10), (False, 1, 1)])
def test_windows_snapshot_read_has_a_short_retry_budget(owner, monkeypatch, windows, failures, attempts):
    status.Monitor(owner).sample()
    calls, waits = [], []
    read_once = status._read_once

    def busy(path):
        assert path == Path(owner.home) / status.FILE
        calls.append(path)
        if len(calls) <= failures:
            raise PermissionError("private")
        return read_once(path)

    with monkeypatch.context() as patch:
        patch.setattr(status, "_read_once", busy)
        patch.setattr(status.storage, "is_windows", lambda: windows)
        patch.setattr(status, "time", Seen(status.time, sleep=waits.append))
        result = status.read_status(owner.home)
    assert len(calls) == attempts and waits == [0.02] * (attempts - 1)
    if attempts > failures:
        assert result["state"] == "current"
    else:
        assert result == {"state": "unknown", "reason": "unreadable"}


def test_held_status_write_is_tried_twice_dropped_and_made_good_by_the_next_sample(owner, monkeypatch):
    """A status write never holds its owner (a review of 14 December 2026). It had the two seconds of the home's
    other files: with the file held by another program a monitored serve gave its first answer two seconds late.
    A sample has two tries with one pause between, and what it could not put in place is dropped whole."""
    monitor = status.Monitor(owner)
    monitor.sample()
    first = status.read_status(owner.home)
    monitor.sent("lan", "confirmed", 11, 1)
    storage = status.storage
    replace, calls = held(status.SAMPLE_TRIES, refused=status.FILE)
    with monkeypatch.context() as patch:
        waits = as_on_windows(patch, replace)
        monitor.sample()
        assert not (Path(owner.home) / (status.FILE + ".tmp")).exists(), "no temporary file is left of a dropped write"
    assert monitor.failed and calls.count(status.FILE) == status.SAMPLE_TRIES == 2
    assert waits == [storage.REPLACE_PAUSE]
    assert status.read_status(owner.home) == first
    monitor.sample()
    current = status.read_status(owner.home)
    assert not monitor.failed and current["sequence"] > first["sequence"]
    assert current["sends"]["lan"]["confirmed"] == 1
    assert not (Path(owner.home) / (status.FILE + ".tmp")).exists()


def test_transports_failed_to_start_and_failed_to_measure(owner, monkeypatch):
    config = Path(owner.home) / "transports" / "bindings.json"
    config.parent.mkdir(exist_ok=True)
    config.write_text("{", encoding="utf-8")
    owner._start_transports()
    row = status.observe(owner)
    assert row["transports"] == row["carry"] == "error"
    config.unlink()
    owner._start_transports()
    assert status.observe(owner)["transports"] == {"up": 0, "down": 0}

    def broken():
        raise RuntimeError("private reason")

    monkeypatch.setattr(owner.transport_service(), "status", broken)
    row = status.observe(owner)
    assert row["transports"] == "error" and "private" not in json.dumps(row)


def test_board_not_listening_before_valid_reply(owner, monkeypatch):
    from io import BytesIO
    stop = threading.Event()
    trace = []

    class Stream(BytesIO):
        def readline(self):
            trace.append(status.observe(owner)["listeners"]["board"])
            line = super().readline()
            if not line:
                stop.set()
            return line

    def stream(*args, **kwargs):
        trace.append(status.observe(owner)["listeners"]["board"])
        return 200, Stream(b'event: ready\ndata: {}\n\nevent: caught_up\ndata: {"next": 1}\n\n'), {}

    monkeypatch.setattr(owner.client, "board_watch_stream", stream, raising=False)
    owner.pokes.run(stop)
    assert trace == ["retrying"] * 7 + ["listening"]
    assert status.observe(owner)["listeners"]["board"] == "off"


def test_first_reply_on_old_board_url_uses_post_id_and_action_kind(owner, monkeypatch):
    records = {key: {"key": "sender"} for key in ("old", "different", "exact", "prior", "legacy", "unrelated")}
    monkeypatch.setattr(owner.pokes, "_state", lambda: {"pokes": records})
    monkeypatch.setattr(owner.pokes, "_left", lambda *args: 60)
    exact = status.action_key(owner.keys.hash, owner._board_identity(), "exact")
    monkeypatch.setattr(owner, "outbox", {
        "queued": {"action_kind": "contact_reply", "post_id": "old", "to_key": "sender"},
        "exact": {"action_key": exact},
    })
    monkeypatch.setattr(owner, "effects", {
        "reserved": {"action_kind": "contact_reply", "post_id": "prior", "to_key": "sender"},
        "other": {"action_kind": "contact_reply", "post_id": "different", "to_key": "another"},
        "unrelated": {"action_kind": "other", "post_id": "unrelated"},
        "legacy": {"action_kind": "contact_reply", "post_id": "legacy"},
    })
    assert status._pokes(owner, int(time.time())) == {"live": 6, "unanswered": 1}


# ------------------------------------------------------------------------------------------------------------------
# What a review of 14 December 2026 found in the local status, each as the test that fails without its fix.


def a_snapshot(folder, owner="running", generation="f00d10c0de451234"):
    """A snapshot as an owner of another generation left it this moment, in a folder no runtime has opened."""
    folder.mkdir(parents=True, exist_ok=True)
    row = {"version": 1, "generation": generation, "sequence": 4, "observed_at": int(time.time()), "steady_s": int(status._steady()),
           "valid_for_s": 30, "owner": owner, "listeners": {"board": "off", "lan": "off"}, "presence": "off",
           "pokes": None, "outbox": None, "transports": None, "carry": None, "wake": None}
    (folder / status.FILE).write_text(json.dumps(row), encoding="utf-8")
    return row


MISSING = {"state": "unknown", "reason": "no_snapshot"}
UNREADABLE = {"state": "unknown", "reason": "unreadable"}


@pytest.mark.parametrize("windows", [True, False])
def test_writer_and_reader_read_the_one_steady_clock_the_format_names(owner, monkeypatch, windows):
    """On Windows the performance counter, elsewhere the monotonic clock, for the writer and the reader alike.
    time.monotonic is the performance counter only from Python 3.13, so before it the Python owner wrote and judged
    steady_s by another clock than every other client on the machine (a review of 14 December 2026)."""
    clocks = {"counter": 5_000_000.25, "monotonic": 9_000_000.75}
    named = "counter" if windows else "monotonic"
    monitor = status.Monitor(owner)
    with monkeypatch.context() as patch:
        patch.setattr(status.storage, "is_windows", lambda: windows)
        patch.setattr(status, "time", Seen(status.time, perf_counter=lambda: clocks["counter"], monotonic=lambda: clocks["monotonic"]))
        assert status._steady() == clocks[named]
        monitor.sample()
        assert json.loads((Path(owner.home) / status.FILE).read_bytes())["steady_s"] == int(clocks[named])
        assert status.read_status(owner.home)["state"] == "current"
        monitor.sample()
        assert monitor.sequence == 1, "nothing has changed, and no ten seconds have passed on that clock"
        clocks[named] += status.HEARTBEAT
        monitor.sample()
        assert monitor.sequence == 2, "the heartbeat is counted on the clock the snapshot is stamped with"


def test_a_goodbye_that_raises_anything_still_lets_go_of_the_home(tmp_path):
    """Nothing the observer does keeps the home taken (a review of 14 December 2026). The goodbye caught two kinds of
    error and let every other through, and the runtime then never came to let go of the home and of its lock."""
    home = str(tmp_path / "home")
    rt = Runtime(home=home, host="https://fake.test", archive=False)
    status.Monitor(rt).start()
    real = rt._save_json

    def save(name, value, *a, **how):
        if name == status.FILE and value.get("owner") == "stopped":
            raise RuntimeError("no goodbye")
        return real(name, value, *a, **how)

    rt._save_json = save
    rt.release()
    assert rt.home_released is True and rt.owns_lock is False
    assert status.read_status(home)["state"] == "current", "the last sample is left, and expires"
    again = Runtime(home=home, host="https://fake.test", archive=False)
    try:
        # And a monitor whose close itself raises: the runtime lets go all the same.
        monitor = status.Monitor(again)
        monitor.start()
        monitor.close = lambda: 1 / 0
    finally:
        again.release()
    assert again.home_released is True and again.owns_lock is False
    status.Monitor.close(monitor)       # its sampler ends here, with nothing more to write
    Runtime(home=home, host="https://fake.test", archive=False).release()


def test_a_monitor_that_cannot_start_leaves_the_command_and_its_exit_code_alone(tmp_path, monkeypatch, capsys):
    """An observer that cannot start is said and left (a review of 14 December 2026). A thread that could not be made,
    or any other error in the start of the monitor, ended the command with 1 before it had done anything."""
    ran = []
    monkeypatch.setattr(cli, "run", lambda args, rt: ran.append(args.command) or 0)
    start = threading.Thread.start

    def refused(thread):
        if thread.name == "aamio-local-status":
            raise RuntimeError("can't start new thread")
        return start(thread)

    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", refused)
        assert cli.main(["--home", str(tmp_path / "thread"), "poke", "watch", "--monitor"]) == 0
    assert ran == ["poke"] and "local status unavailable (RuntimeError)" in capsys.readouterr().err
    assert status.read_status(tmp_path / "thread")["state"] == "stopped", "the first sample was written, and the goodbye after it"

    def broken(monitor):
        raise RuntimeError("no monitor")

    with monkeypatch.context() as patch:
        patch.setattr(status.Monitor, "start", broken)
        assert cli.main(["--home", str(tmp_path / "start"), "serve", "--monitor"]) == 0
    assert ran == ["poke", "serve"] and "local status unavailable (RuntimeError)" in capsys.readouterr().err
    assert status.read_status(tmp_path / "start") == MISSING


def test_a_first_sample_that_fails_and_cannot_even_say_so_is_not_its_owner_s_failure(owner, monkeypatch):
    """The first sample is taken in the owner's own thread, at its start. When it failed and the owner's logger failed
    as well, the error went up into the command (a review of 14 December 2026)."""
    def full(*a, **how):
        raise OSError(errno.ENOSPC, "No space left on device")

    def no_log(line):
        raise RuntimeError("no log")

    monitor = status.Monitor(owner)
    with monkeypatch.context() as patch:
        patch.setattr(owner, "_save_json", full)
        patch.setattr(owner, "log", no_log)
        try:
            monitor.start()
            assert monitor.failed and status.read_status(owner.home) == MISSING
        finally:
            monitor.close()


def test_the_goodbye_waits_a_quarter_of_a_second_for_a_held_file_and_no_longer(owner, monkeypatch):
    """A clean stop took two to three and a half seconds longer while another program held the status file (a review of
    14 December 2026). The goodbye has six tries with five pauses of 50 ms, and what it could not write is dropped."""
    monitor = status.Monitor(owner)
    monitor.sample()
    storage = status.storage
    replace, calls = held(10 ** 6, refused=status.FILE)
    with monkeypatch.context() as patch:
        waits = as_on_windows(patch, replace)
        monitor.close()
    assert calls.count(status.FILE) == status.GOODBYE_TRIES == 6
    assert waits == [storage.REPLACE_PAUSE] * 5 and storage.REPLACE_PAUSE == 0.05
    assert not (Path(owner.home) / (status.FILE + ".tmp")).exists()
    assert status.read_status(owner.home)["state"] == "current", "the last sample is left, and expires"


def test_the_home_s_other_files_keep_their_two_seconds(owner, monkeypatch):
    """Only the status file has a short budget of its own: every other file of the home is tried as long as before."""
    storage = status.storage
    replace, calls = held(10 ** 6, refused="state.json")
    with monkeypatch.context() as patch:
        waits = as_on_windows(patch, replace)
        with pytest.raises(PermissionError):
            owner.save_state()
    assert calls.count("state.json") == storage.REPLACE_TRIES == 40 and waits == [storage.REPLACE_PAUSE] * 39


def test_a_status_write_that_fails_leaves_no_temporary_file(owner, monkeypatch):
    """The temporary file of a write that did not get there lay in the home until the next owner tidied it (a review
    of 14 December 2026). Here the disk is full when the bytes are to be made fast."""
    from aamio import runtime as runtime_module

    def full(descriptor):
        raise OSError(errno.ENOSPC, "No space left on device")

    monitor = status.Monitor(owner)
    monitor.sample()
    first = (Path(owner.home) / status.FILE).read_bytes()
    monitor.sent("lan", "confirmed", 11, 1)
    with monkeypatch.context() as patch:
        patch.setattr(runtime_module, "os", Seen(runtime_module.os, fsync=full))
        monitor.sample()
    assert monitor.failed
    assert [name for name in os.listdir(owner.home) if name.startswith(status.FILE)] == [status.FILE]
    assert (Path(owner.home) / status.FILE).read_bytes() == first
    monitor.sample()
    assert not monitor.failed and status.read_status(owner.home)["sends"]["lan"]["confirmed"] == 1


@pytest.mark.parametrize("kind", [stat.S_IFLNK, stat.S_IFIFO, stat.S_IFCHR, stat.S_IFDIR, stat.S_IFSOCK])
def test_the_reader_opens_a_regular_file_and_nothing_else(tmp_path, monkeypatch, kind):
    """A link at the name is not followed, and a pipe or a device is never opened (a review of 14 December 2026): the
    reader waited in the open itself for a writer that was not there, and read whatever a link pointed at. The name
    is made to look like each kind here, over a snapshot that reads as current, and the open is never reached."""
    a_snapshot(tmp_path / "home")
    assert status.read_status(tmp_path / "home")["state"] == "current"
    opened = []

    def looks(path, *a, **how):
        return os.stat_result((kind | 0o600, 0, 0, 1, 0, 0, 0, 0, 0, 0))

    def must_not(path, *a, **how):
        opened.append(path)
        raise AssertionError("opened what is no regular file")

    monkeypatch.setattr(status, "os", Seen(status.os, lstat=looks, open=must_not))
    assert status.read_status(tmp_path / "home") == UNREADABLE
    assert opened == []


def test_a_folder_a_link_or_a_pipe_at_the_name_is_unreadable_and_never_waited_for(tmp_path):
    """The same with the things themselves, where this system and this user can make them."""
    a_snapshot(tmp_path / "elsewhere")
    (tmp_path / "folder" / status.FILE).mkdir(parents=True)
    assert status.read_status(tmp_path / "folder") == UNREADABLE
    try:
        (tmp_path / "link").mkdir()
        os.symlink(tmp_path / "elsewhere" / status.FILE, tmp_path / "link" / status.FILE)
        (tmp_path / "dangling").mkdir()
        os.symlink(tmp_path / "nowhere", tmp_path / "dangling" / status.FILE)
    except (OSError, NotImplementedError):
        pass        # Windows, for a user who may not make links
    else:
        assert status.read_status(tmp_path / "link") == UNREADABLE, "a link to a good snapshot is not followed"
        assert status.read_status(tmp_path / "dangling") == UNREADABLE, "and a link to nothing is a link, not nothing"
    if hasattr(os, "mkfifo"):
        (tmp_path / "pipe").mkdir()
        os.mkfifo(tmp_path / "pipe" / status.FILE)
        answers = []
        reader = threading.Thread(target=lambda: answers.append(status.read_status(tmp_path / "pipe")), daemon=True)
        reader.start()
        reader.join(5)
        assert answers == [UNREADABLE], "a reading never waits for somebody to write into a pipe"


def test_missing_is_one_answer_on_every_system(tmp_path, monkeypatch):
    """Nothing at the name, no home, and a home that is itself a file are no_snapshot, whichever of its two errors a
    system has for the last: it was no_snapshot on Windows and unreadable elsewhere (a review of 14 December 2026).
    What is there and cannot be opened or read is unreadable."""
    (tmp_path / "empty").mkdir()
    (tmp_path / "file").write_text("a home that is a file", encoding="utf-8")
    for home in (tmp_path / "nothing", tmp_path / "empty", tmp_path / "file", tmp_path / "nothing" / "deeper"):
        assert status.read_status(home) == MISSING, home
    assert sorted(path.name for path in tmp_path.iterdir()) == ["empty", "file"], "a reading makes nothing"
    a_snapshot(tmp_path / "home")
    for error, answer in ((FileNotFoundError(errno.ENOENT, "nothing"), MISSING), (NotADirectoryError(errno.ENOTDIR, "no folder"), MISSING),
                          (PermissionError(errno.EACCES, "denied"), UNREADABLE), (OSError(errno.EIO, "no read"), UNREADABLE),
                          (OSError(errno.ELOOP, "a link"), UNREADABLE), (IsADirectoryError(errno.EISDIR, "a folder"), UNREADABLE)):
        def refuse(path, error=error):
            raise error

        with monkeypatch.context() as patch:
            patch.setattr(status, "_read_once", refuse)
            patch.setattr(status, "time", Seen(status.time, sleep=lambda seconds: None))
            assert status.read_status(tmp_path / "home") == answer, error


def test_a_home_on_another_machine_is_not_gone_to(tmp_path, monkeypatch):
    """On Windows a home named as a share on another machine, a pipe or a device is unreadable without a look at it:
    a reading never goes to the network (a review of 14 December 2026). A home on this machine's own disks is read,
    however its path is written."""
    looked = []

    def must_not(path, *a, **how):
        looked.append(path)
        raise AssertionError("looked at a home that is not on this machine")

    with monkeypatch.context() as patch:
        patch.setattr(status, "os", Seen(status.os, lstat=must_not, open=must_not))
        patch.setattr(status.storage, "is_windows", lambda: True)
        for home in ("\\\\server\\share\\home", "//server/share/home", "\\\\?\\UNC\\server\\share\\home", "\\\\.\\pipe\\home",
                     Path("//server/share/home")):
            assert status.read_status(home) == UNREADABLE, home
        assert looked == []
        for home in ("C:\\home", "c:/home", "\\\\?\\C:\\home", "\\\\?\\c:", "home", "..\\home", "/home/aamio"):
            assert status._elsewhere(home) is False, home
        patch.setattr(status.storage, "is_windows", lambda: False)
        assert status._elsewhere("//server/share/home") is False, "elsewhere two separators are only a path"
    if os.name == "nt":
        a_snapshot(tmp_path / "home")
        assert status.read_status("\\\\?\\" + str(tmp_path / "home"))["state"] == "current"


@pytest.mark.parametrize("size,elapsed", [(10.0, 1), (-1, 1), (None, 1), (True, 1), (2**63, 1), (10, float("nan")),
                                          (10, float("inf")), (10, "7"), (10, None), (10, True)])
def test_a_send_report_that_is_no_count_is_not_counted_and_stops_no_write(owner, size, elapsed):
    """One such value made every later row one the writer itself refused: nothing more was written until the owner was
    started again, and a reader saw a live owner go stale (a review of 14 December 2026)."""
    monitor = status.Monitor(owner)
    monitor.sample()
    try:
        monitor.sent("lan", "confirmed", size, elapsed)
    except Exception:
        pass        # the one caller, in transports.py, swallows what a report raises
    monitor.sent("lan", "confirmed", 7, 3)
    monitor.sample()
    row = status.read_status(owner.home)
    assert row["state"] == "current" and row["sequence"] == 2
    assert row["sends"] == {"lan": {"confirmed": 1, "queued": 0, "handed_over": 0, "unknown": 0, "bytes": 7, "confirmed_ms": 3}}


def test_a_send_s_time_is_whole_milliseconds_a_half_to_the_even_one_and_never_below_zero(owner):
    """A time that came as a fraction made the row one the writer refused; it is rounded as the format says."""
    monitor = status.Monitor(owner)
    for elapsed in (0.5, 1.5, 2.5, -3.2, 7):
        monitor.sent("lan", "confirmed", 1, elapsed)
    monitor.sample()
    assert status.read_status(owner.home)["sends"]["lan"] == {"confirmed": 5, "queued": 0, "handed_over": 0, "unknown": 0,
                                                             "bytes": 5, "confirmed_ms": 0 + 2 + 2 + 0 + 7}


def test_one_group_that_cannot_be_counted_is_error_and_every_other_group_is_written(owner):
    """An error of a kind that was not on the list ended the whole sample (a review of 14 December 2026): one entry of
    the outbox that is no object, and nothing was written at all."""
    owner.outbox["broken"] = ["no", "object"]
    try:
        monitor = status.Monitor(owner)
        monitor.sample()
        row = status.read_status(owner.home)
    finally:
        del owner.outbox["broken"]
    assert row["state"] == "current" and row["pokes"] == "error" and row["outbox"] == "error"
    assert row["wake"] is None and row["presence"] == "off" and row["listeners"] == {"board": "off", "lan": "off"}
    assert status._count(lambda: {"up": 1, "down": 0}) == {"up": 1, "down": 0} and status._count(lambda: None) is None
    assert status._count(lambda: {"up": -1, "down": 0}) == "error" and status._count(lambda: 1 / 0) == "error"


@pytest.mark.parametrize("how", ["close", "release"])
def test_stopped_is_the_owner_s_last_write_after_its_listener_and_transports_and_before_its_lock(tmp_path, how):
    """The order of a close and of a release, as a review of 14 December 2026 found it to be: the goodbye is written
    when the listener and the transports have been stopped and what the runtime holds is saved, while the home is
    still this process's, and nothing is written after it. Then the lock goes."""
    home = str(tmp_path / "home")
    rt = Runtime(home=home, host="https://fake.test", archive=False)
    rt.client = Board().client()
    status.Monitor(rt).start()
    order = []
    for name in ("_stop_transports", "_wait_for_threads", "save_state", "save_outbox", "_release_lock"):
        def step(*a, _real=getattr(rt, name), _name=name, **more):
            order.append(_name)
            return _real(*a, **more)

        setattr(rt, name, step)
    real = rt._save_json

    def save(name, value, *a, **more):
        if name != status.FILE:
            order.append("write " + name)
        elif value["owner"] == "stopped":
            order.append("goodbye")
            assert rt.owns_lock is True and rt.home_released is False, "the home is still this process's"
            assert how == "release" or rt.stop.is_set(), "the listener has been told to stop"
        return real(name, value, *a, **more)

    rt._save_json = save
    getattr(rt, how)()
    if how == "close":
        assert order[:2] == ["_stop_transports", "_wait_for_threads"]
        assert order.index("save_state") < order.index("save_outbox") < order.index("goodbye")
    else:
        assert order[0] == "_stop_transports"
    assert order[-2:] == ["goodbye", "_release_lock"], order
    assert status.read_status(home)["state"] == "stopped"


def test_an_owner_that_takes_the_home_takes_the_earlier_owner_s_snapshot_away(tmp_path, capsys):
    """Its writer is gone once another process holds the lock. Left lying, "stopped" stood under an owner that was
    started without --monitor, and a killed owner's counts read as current under the next one (a review of 14
    December 2026). A reader takes nothing away."""
    home = tmp_path / "home"
    left = a_snapshot(home)
    kept = (home / status.FILE).read_bytes()
    assert status.read_status(home)["state"] == "current"
    assert cli.main(["--home", str(home), "status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["generation"] == left["generation"]
    assert (home / status.FILE).read_bytes() == kept and os.listdir(home) == [status.FILE], "aamio status removes and makes nothing"
    plain = Runtime(home=str(home), host="https://fake.test", archive=False)
    try:
        assert status.read_status(home) == MISSING, "an owner without monitoring: nothing is said of it, and nothing of the one before"
    finally:
        plain.release()
    assert status.read_status(home) == MISSING
    a_snapshot(home, owner="stopped")
    monitored = Runtime(home=str(home), host="https://fake.test", archive=False)
    try:
        monitor = status.Monitor(monitored)
        monitor.start()
        row = status.read_status(home)
        assert row["state"] == "current" and row["sequence"] == 1
        assert row["generation"] == monitor.generation != left["generation"]
    finally:
        monitored.release()
    last = status.read_status(home)
    assert last["state"] == "stopped" and last["generation"] == monitor.generation and last["sequence"] == 2


def test_only_the_holder_of_the_lock_takes_a_snapshot_away_and_what_cannot_be_removed_is_left_without_a_word(owner, tmp_path):
    """Never before the lock is held: a runtime that is refused the home leaves its owner's snapshot where it is. And
    one that cannot remove what it finds starts all the same and says nothing of it (a review of 14 December 2026)."""
    monitor = status.Monitor(owner)
    monitor.sample()
    with pytest.raises(RuntimeError):
        Runtime(home=owner.home, host="https://fake.test", archive=False)
    assert status.read_status(owner.home)["generation"] == monitor.generation
    stuck = tmp_path / "stuck"
    stuck.mkdir(mode=0o700)
    (stuck / status.FILE).mkdir(mode=0o700)       # a folder at the name: an unlink does not take it
    said = []
    rt = Runtime(home=str(stuck), host="https://fake.test", archive=False, log=said.append)
    try:
        assert (stuck / status.FILE).is_dir() and not [line for line in said if "status" in line]
        assert not [note for note in getattr(rt, "attention", {}).values() if "status" in note["what"]]
    finally:
        rt.release()

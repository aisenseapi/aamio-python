"""The review of 14 December 2026. Each test here fails on the version that was reviewed, 0.1.0a3."""
from io import BytesIO
import json
import time

import pytest

from aamio import local_status
from aamio_monitor import model
from aamio_monitor.cli import main, terminal
from aamio_monitor.model import History, capture, sources


def bridge(at, **updates):
    row = dict(version=1, observed_at=at, kind="bridge", state="up", queued=1, handed_over=7, tx_unknown=0)
    row.update(updates)
    return (json.dumps(row) + "\n").encode()


def owner(**updates):
    row = dict(version=1, generation="0123456789abcdef", sequence=5, observed_at=int(time.time()),
               steady_s=int(local_status._steady()), valid_for_s=30, owner="running",
               listeners=dict(board="listening", lan="off"), presence="published",
               pokes=dict(live=0, unanswered=0), outbox=dict(pending=0, unknown=0),
               transports=None, carry=None, wake=None)
    row.update(updates)
    return json.dumps(row)


def test_capture_skips_what_is_no_sample_and_goes_on(tmp_path):
    now = int(time.time())
    said = []
    lines = (bridge(now, queued=1) + b"bridge: port reopened\n" + b"\n" + bridge(now - 5, queued=2)
             + b"x" * 5000 + b"\n" + bridge(now, queued=3))
    assert capture(tmp_path, BytesIO(lines), said.append) == 2
    assert model.read_feed(tmp_path / model.FILE)["queued"] == 3
    assert said and all(s.startswith("sample not taken") for s in said) and len(said) == len(set(said))
    assert sorted(p.name for p in tmp_path.iterdir()) == [model.FILE]


def test_capture_takes_samples_again_after_the_calendar_clock_was_set_back(tmp_path, monkeypatch):
    t = int(time.time())
    monkeypatch.setattr(model.time, "time", lambda: t + 3600)
    assert capture(tmp_path, BytesIO(bridge(t + 3600, queued=1))) == 1
    monkeypatch.setattr(model.time, "time", lambda: t)
    assert capture(tmp_path, BytesIO(bridge(t, queued=2))) == 1
    assert model.read_feed(tmp_path / model.FILE)["queued"] == 2


def test_feed_of_a_writer_gone_is_not_fresh_after_the_calendar_clock_was_set_back(tmp_path, monkeypatch):
    t = int(time.time()) - 3600
    monkeypatch.setattr(model.time, "time", lambda: t + 5)
    capture(tmp_path, BytesIO(bridge(t)))
    steady = model._steady()
    monkeypatch.setattr(model, "_steady", lambda: steady + 3600)   # an hour has passed
    monkeypatch.setattr(model.time, "time", lambda: t + 10)        # and the calendar clock was set back
    sample = History(sources([], [f"bro={tmp_path}"])).poll()
    assert sample["nodes"]["bro"] == {"kind": "bridge", "state": "unknown", "reason": "clock_changed"}
    assert sample["alerts"] == ["bro: clock_changed"]


@pytest.mark.parametrize("changes", [dict(version=3), dict(version=3, inbox="unread")])
def test_a_status_version_this_view_does_not_know_is_not_shown_as_fine(tmp_path, monkeypatch, changes):
    reading = dict(json.loads(owner()), state="current", **changes)
    monkeypatch.setattr(local_status, "read_status", lambda home: reading)
    sample = History(sources([f"h={tmp_path}"], [])).poll()
    assert sample["alerts"] == ["h: unsupported_version"]
    assert main(["--home", f"h={tmp_path}", "--json"]) == 1


def test_a_board_or_presence_word_not_named_as_fine_alerts(tmp_path, monkeypatch):
    reading = dict(json.loads(owner(presence="expired", listeners=dict(board="paused", lan="off"))), state="current")
    monkeypatch.setattr(local_status, "read_status", lambda home: reading)
    assert History(sources([f"h={tmp_path}"], [])).poll()["alerts"] == ["h: board paused", "h: presence expired"]


def test_a_source_that_cannot_be_shown_is_an_alert_and_the_others_are_still_read(tmp_path, monkeypatch):
    bad, good = tmp_path / "bad", tmp_path / "good"
    bad.mkdir()
    good.mkdir()
    (good / local_status.FILE).write_text(owner(), encoding="utf-8")
    real = local_status.read_status
    odd = dict(json.loads(owner()), state="current", outbox="stalled")   # a value no counter group holds

    monkeypatch.setattr(local_status, "read_status", lambda home: odd if home == bad else real(home))
    sample = History(sources([f"bad={bad}", f"good={good}"], [])).poll()
    assert sample["nodes"]["good"]["state"] == "current"
    assert sample["nodes"]["bad"] == {"kind": "home", "state": "unknown", "reason": "monitor_error"}
    assert sample["alerts"] == ["bad: monitor_error (TypeError)"]
    assert main(["--home", f"bad={bad}", "--json"]) == 1


def test_the_first_sample_of_an_owner_is_not_shown_as_fine(tmp_path):
    (tmp_path / local_status.FILE).write_text(
        owner(sequence=1, presence="off", listeners=dict(board="off", lan="off")), encoding="utf-8")
    assert History(sources([f"h={tmp_path}"], [])).poll()["alerts"] == ["h: owner starting"]
    assert main(["--home", f"h={tmp_path}", "--json"]) == 1


def test_published_presence_is_not_shown_as_an_inbox_that_is_read(tmp_path):
    (tmp_path / local_status.FILE).write_text(owner(), encoding="utf-8")
    sample = History(sources([f"h={tmp_path}"], [])).poll()
    assert not sample["alerts"]
    assert "inbox reading not observed" in terminal(sample)


def test_a_stopped_home_keeps_when_it_was_last_written(tmp_path):
    at = int(time.time())
    (tmp_path / local_status.FILE).write_text(owner(owner="stopped", observed_at=at), encoding="utf-8")
    node = History(sources([f"h={tmp_path}"], [])).poll()["nodes"]["h"]
    assert node == {"kind": "home", "state": "stopped", "reason": "stopped", "observed_at": at}


def test_the_window_goes_on_after_a_reading_that_failed(tmp_path):
    tk = pytest.importorskip("tkinter")
    from aamio_monitor.window import WARN, Dashboard
    (tmp_path / local_status.FILE).write_text(owner(), encoding="utf-8")
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("No local display for Tk")
    root.withdraw()
    history = History(sources([f"h={tmp_path}"], []))
    display = Dashboard(root, history, 1)
    real = history.poll
    calls = []

    def once():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("one reading failed")
        return real()

    history.poll = once
    try:
        display.refresh()
        assert root.tk.call("after", "info")
        assert display.health.cget("fg") == WARN and "old" in display.health.cget("text")
        (tmp_path / local_status.FILE).write_text(owner(owner="stopped"), encoding="utf-8")
        display.refresh()
        assert display.nodes.set("h", "col2") == "stopped"
        assert "inbox" not in display.health.cget("text") and "stopped" in display.health.cget("text")
    finally:
        display.close()

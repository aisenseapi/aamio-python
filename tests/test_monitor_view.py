"""Local snapshots only. No identity, remote service or device is required."""
from io import BytesIO
import json
import sys
import time

import pytest

from aamio.local_status import FILE as HOME_FILE
from aamio_monitor import model
from aamio_monitor.cli import main, terminal
from aamio_monitor.model import FILE, History, capture, sources


def line(kind="bridge", **updates):
    row = dict(version=1, observed_at=int(time.time()), kind=kind, queued=2)
    if kind == "bridge":
        row.update(state="up", handed_over=1, tx_unknown=0)
    else:
        row.update(state="sampled", confirmed=3)
    return (json.dumps({**row, **updates}) + "\n").encode()


def owner(**updates):
    row = dict(version=1, generation="d05d7eacab003333", sequence=12, observed_at=int(time.time()),
               steady_s=int(time.monotonic()), valid_for_s=30, owner="running",
               listeners=dict(board="listening", lan="off"), presence="off",
               pokes=dict(unanswered=2, live=3), transports=dict(up=1, down=0),
               carry=dict(unknown=0, awaiting_receipt=2), wake=None, outbox=dict(pending=1, unknown=0))
    return json.dumps({**row, **updates})


def test_no_side_effect_and_no_repeated_alert(tmp_path, capsys):
    missing = tmp_path / "none"
    history = History(sources([f"a={missing}"], []))
    assert history.poll()["new_alerts"] == ["a: no_snapshot"]
    assert not history.poll()["new_alerts"]
    assert main(["--home", f"a={missing}", "--json"]) == 1
    text = capsys.readouterr().out
    assert "no_snapshot" in text and str(missing) not in text
    assert not missing.exists()


def test_core_without_local_status_says_so_and_feeds_and_results_still_read(tmp_path, capsys, monkeypatch):
    monkeypatch.setitem(sys.modules, "aamio.local_status", None)
    home = tmp_path / "untouched"
    with monkeypatch.context() as guard:
        guard.setattr(model, "inspect", lambda *_: pytest.fail("polled before checking core"))
        assert main(["--home", f"owner={home}", "--gui"]) == 2
    error = capsys.readouterr()
    assert "local status" in error.err and not error.out and not home.exists()
    # Feeds and recorded results are read by the model; the command line takes them with the programs that write them.
    capture(tmp_path, BytesIO(line("relay")))
    model.record(tmp_path, "mqtt", BytesIO(b'{"status":"confirmed","seq":1}'))
    nodes = History(sources([], [f"link={tmp_path}"], [f"sensor={tmp_path}"])).poll()["nodes"]
    assert nodes["sensor"]["state"] == "confirmed" and nodes["link"]["queued"] == 2


def test_local_status_v1_v2_and_stop(tmp_path):
    path = tmp_path / HOME_FILE
    path.write_text(owner(), encoding="utf-8")
    history = History(sources([f"unit={tmp_path}"], []), size=2)
    sample = history.poll()
    assert "pokes unanswered 2" in terminal(sample)
    assert not sample["alerts"] and "generation" not in json.dumps(sample)
    assert history.values["unit"][0] == 3
    metrics = dict(confirmed=2, confirmed_ms=250, queued=0, unknown=1, handed_over=1, bytes=240)
    path.write_text(owner(version=2, sends={"lan": metrics}), encoding="utf-8")
    assert "lan  2 confirmed from 4 returned calls" in terminal(history.poll())
    assert "125 ms" in terminal(history.poll())
    path.write_text(owner(owner="stopped"), encoding="utf-8")
    stopped = history.poll()
    assert stopped["alerts"] == ["unit: stopped"]
    assert "unanswered" not in str(stopped)
    assert list(history.values["unit"]) == [3, None]


def test_alerts_include_uncertain_state_and_retry(tmp_path):
    path = tmp_path / HOME_FILE
    path.write_text(owner(listeners=dict(board="retrying", lan="off"), wake=dict(active=1, uncertain=1),
                          transports="error", presence="failed"), encoding="utf-8")
    assert History(sources([f"a={tmp_path}"], [])).poll()["new_alerts"] == [
        "a: board retrying", "a: presence failed", "a: transports unavailable", "a: wake uncertain"]
    path.write_text(owner(extra="do not display"), encoding="utf-8")
    sample = History(sources([f"a={tmp_path}"], [])).poll()
    assert sample["alerts"] == ["a: unreadable"] and "do not display" not in str(sample)


def test_unproven_presence_and_unavailable_transports_alert(tmp_path):
    (tmp_path / HOME_FILE).write_text(owner(presence="unknown", transports="error", carry="error"), encoding="utf-8")
    sample = History(sources([f"a={tmp_path}"], [])).poll()
    assert sample["alerts"] == ["a: carry unavailable", "a: presence unknown", "a: transports unavailable"]
    assert main(["--home", f"a={tmp_path}"]) == 1


def test_owner_replacement_breaks_plot_and_alerts_for_a_while_without_exposing_identity(tmp_path):
    clock = [1000.0]
    path = tmp_path / HOME_FILE
    path.write_text(owner(), encoding="utf-8")
    history = History(sources([f"a={tmp_path}"], []), clock=lambda: clock[0])
    assert not history.poll()["alerts"]
    for n in (1, 2):
        generation = str(n) * 16
        path.write_text(owner(generation=generation, sequence=2), encoding="utf-8")
        sample = history.poll()
        assert sample["new_alerts"] == [f"a: owner replaced ({n} since monitoring started)"]
        assert generation not in json.dumps(sample) and "generation" not in terminal(sample)
        assert list(history.values["a"]) == [3]
        again = history.poll()
        assert again["alerts"] == [f"a: owner replaced ({n} since monitoring started)"] and not again["new_alerts"]
        assert again["nodes"]["a"]["restarts"] == n and f"owner replaced {n} times" in terminal(again)
        clock[0] += model.STICKY
        assert not history.poll()["alerts"] and history.restarts["a"] == n


def test_partial_queue_failure_cannot_look_empty(tmp_path):
    (tmp_path / HOME_FILE).write_text(owner(pokes="error", carry="error", outbox=dict(pending=0, unknown=0)), encoding="utf-8")
    history = History(sources([f"a={tmp_path}"], []))
    assert history.poll()["alerts"] == ["a: carry unavailable", "a: pokes unavailable"]
    assert history.values["a"][-1] is None


def test_stream_capture_recovery_age_and_separate_sources(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    now = start = int(time.time())
    steady = model._steady()
    monkeypatch.setattr(model.time, "time", lambda: now)
    # Time passes on both clocks, as it does: only the calendar clock moving is a clock that was changed.
    monkeypatch.setattr(model, "_steady", lambda: steady + (now - start))
    assert capture(a, BytesIO(line() + line(tx_unknown=2))) == 2
    assert capture(b, BytesIO(b"\xef\xbb\xbf" + line("relay"))) == 1
    h = History(sources([], [f"a={a}", f"b={b}"]))
    s = h.poll()
    assert len(s["new_alerts"]) == 1 and "3 confirmed stored" in terminal(s)
    assert not h.poll()["new_alerts"]
    capture(a, BytesIO(line()))
    assert not h.poll()["alerts"]
    now += 30
    s = h.poll()
    assert s["new_alerts"] == ["a: stale", "b: stale"]
    assert "confirmed" not in terminal(s) and list(h.values["a"])[-1] is None
    capture(a, BytesIO(line(state="stopped")))
    assert h.poll()["new_alerts"] == ["a: stopped"]


@pytest.mark.parametrize("bad", [
    b"", b"[]", b"{" * 1300, b"x" * 2049, b"\xff", b'{"kind":"relay","kind":"bridge"}',
    line(secret="never log"), line(queued=True), line(queued=-1), line(tx_unknown=2**63),
    line(state="sampled"), line("relay", state="up"), line(observed_at=0),
    line(observed_at=2**60), line("relay"), line().replace(b'"version": 1', b'"version": 1,"version": 1')
], ids=["empty", "array", "nested", "size", "utf8", "duplicate-kind", "extra", "bool", "negative", "huge",
        "bridge-state", "relay-state", "old", "future", "mixed", "duplicate-version"])
def test_bad_or_mixed_input_does_not_clobber_last_good_snapshot(tmp_path, bad):
    capture(tmp_path, BytesIO(line()))
    path = tmp_path / FILE
    before = path.read_bytes()
    with pytest.raises((ValueError, RecursionError)):
        capture(tmp_path, BytesIO(bad))
    assert path.read_bytes() == before and list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("args", [[], ["--home", "=bad"], ["--home", "x=a", "--home", "x=b"],
                                  ["--home", "bad label=a"], ["--home", "a="],
                                  ["--home", "x" * 32 + "=d"], ["--home", "x"]])
def test_invalid_sources(args):
    assert main(args) == 2


@pytest.mark.parametrize("args", [["--feed", "a=b"], ["--result", "a=b"], ["--capture", "d"], ["--record-files", "d"],
                                  ["--record-mqtt", "d"]])
def test_inputs_of_unreleased_programs_are_not_taken_by_this_version(args):
    with pytest.raises(SystemExit) as stop:
        main(args)
    assert stop.value.code == 2


@pytest.mark.parametrize("pairs", [(["x=a"], ["x=b"]), ([], ["bad label=a"]), ([], ["a="]), ([], ["x"])])
def test_the_model_refuses_bad_feed_labels(pairs):
    with pytest.raises(ValueError):
        sources(*pairs)


def test_tk_local_display(tmp_path):
    tk = pytest.importorskip("tkinter")
    from aamio_monitor.window import Dashboard
    capture(tmp_path, BytesIO(line("relay")))
    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("No local display for Tk")
    root.withdraw()
    display = Dashboard(root, History(sources([], [f"node={tmp_path}"])), 2)
    try:
        display.refresh()
        root.update()
        assert display.nodes.selection() == ("node",)
        assert display.nodes.set("node", "col3") == "2"
        assert len(display.chart.find_all()) >= 4
        assert not display.bell.get()
    finally:
        display.close()

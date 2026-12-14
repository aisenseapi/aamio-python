"""Installed package boundaries, replacement and partial observation."""
import io
import json
import time

import pytest

from aamio_monitor import model, results
from aamio_monitor.cli import main


def snapshot(count):
    return io.BytesIO(json.dumps(dict(kind="relay", version=1, state="sampled",
                                      queued=count, confirmed=0, observed_at=int(time.time()))).encode())


@pytest.mark.parametrize("code", ["confirmed", "unknown", "not_sent"])
def test_history_keeps_unknown_visible(tmp_path, code):
    raw = dict(status="confirmed", last_seq=9, history=[
        dict(attempt=1, seq=8, status=code, error="private"),
        dict(attempt=2, seq=9, status="confirmed")])
    model.record(tmp_path, "mqtt", io.BytesIO(json.dumps(raw).encode()))
    view = model.History(model.sources([], [], [f"sensor={tmp_path}"])).poll()
    assert bool(view["alerts"]) == (code == "unknown")
    assert view["nodes"]["sensor"]["unknown_attempts"] == int(code == "unknown")
    assert "private" not in str(view)
    assert "seq" not in (tmp_path / results.RESULT).read_text()


def test_safe_refusal_is_not_a_receipt(tmp_path):
    model.record(tmp_path, "mqtt", io.BytesIO(b'{"status":"not_sent","seq":3,"error":"carry_not_sent"}'))
    assert model.History(model.sources([], [], [f"a={tmp_path}"])).poll()["alerts"]
    for raw in (dict(status="confirmed", last_seq=0), dict(status="confirmed", last_seq=1, history=["x"]),
                dict(status="not_sent", seq=True), dict(status="confirmed", seq=1, history=[])):
        with pytest.raises(ValueError):
            results.project("mqtt", raw)


def test_interrupted_sync_is_not_all_saved(tmp_path):
    raw = dict(mode="apply", state="unknown", payload_bytes=155,
               files=[dict(state=item) for item in ("saved", "unknown", "not_attempted")])
    model.record(tmp_path, "files", io.BytesIO(json.dumps(raw).encode()))
    view = model.History(model.sources([], [], [f"x={tmp_path}"])).poll()
    assert view["nodes"]["x"]["saved"] == 1 and view["nodes"]["x"]["items"] == 3
    assert view["alerts"] == ["x: last apply reported unknown"]
    with pytest.raises(ValueError):
        results.project("files", dict(raw, state="ok"))


@pytest.mark.parametrize("deny", [1, 5, 6])
def test_transient_sharing_conflict_or_keep_old(tmp_path, monkeypatch, deny):
    model.capture(tmp_path, snapshot(1))
    replace = model.os.replace
    count = 0

    def busy(src, dst):
        nonlocal count
        count += 1
        if count <= deny:
            raise PermissionError()
        return replace(src, dst)

    monkeypatch.setattr(model.os, "replace", busy)
    monkeypatch.setattr(model.time, "sleep", lambda _: None)
    if deny == 6:
        # The sample is not taken and the capture says so; it no longer ends on it.
        said = []
        with pytest.raises(ValueError, match="missing sample"):
            model.capture(tmp_path, snapshot(2), said.append)
        assert said == ["sample not taken (PermissionError); the last good sample stays"]
    else:
        assert model.capture(tmp_path, snapshot(2)) == 1
    assert count == min(deny + 1, 6)
    assert model.read_feed(tmp_path / model.FILE)["queued"] == (1 if deny == 6 else 2)
    assert not list(tmp_path.glob(".observe-*"))


def test_unknown_sends_in_v2_are_visible(tmp_path):
    from aamio.local_status import FILE
    stats = dict(confirmed=1, confirmed_ms=23, unknown=1, handed_over=0, queued=0, bytes=71)
    data = dict(version=2, sequence=5, generation="0123456789abcdef", observed_at=int(time.time()),
                steady_s=int(time.perf_counter()), valid_for_s=30, owner="running",
                listeners=dict(board="off", lan="requested"), presence="off",
                pokes=None, transports=None, carry=None, wake=None, outbox=None, sends={"lan": stats})
    (tmp_path / FILE).write_text(json.dumps(data), encoding="utf-8")
    view = model.History(model.sources([f"x={tmp_path}"], [])).poll()
    assert view["alerts"] == ["x: lan unknown send outcomes in this session"]
    assert data["generation"] not in str(view)

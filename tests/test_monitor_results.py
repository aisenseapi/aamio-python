"""CLI results are explicit local observations. They never stand in for a live feed."""
from io import BytesIO
import json
import sys
from types import SimpleNamespace

import pytest
from aamio_monitor import model, results
from aamio_monitor.cli import main, terminal


def input_of(**data):
    return BytesIO(json.dumps(data).encode())


def history(folder):
    return model.History(model.sources([], [], [f"test={folder}"]))


def test_results_are_projected_and_expire(tmp_path, monkeypatch):
    now = 1800000000
    monkeypatch.setattr(results.time, "time", lambda: now)
    view = history(tmp_path)
    model.record(tmp_path, "files", input_of(state="paused", id="private", parts=[2], payload_bytes=491))
    first = view.poll()
    assert len(first["alerts"]) == 1 and "paused" in first["alerts"][0]
    assert view.values["test"][-1] is None and not view.poll()["new_alerts"]
    model.record(tmp_path, "files", input_of(state="saved", id="private", name="secret", sha256="a" * 64))
    latest = view.poll()
    assert latest["cleared_alerts"] == first["alerts"] and not latest["alerts"]
    assert "recorded" in terminal(latest) and "0 B" not in terminal(latest)
    assert latest["nodes"]["test"]["payload_bytes"] is None
    for s in ["private", "secret", "a" * 64]:
        assert s not in str(latest) + (tmp_path / results.RESULT).read_text()
    now += 86400
    assert view.poll()["nodes"]["test"] == dict(kind="files", state="unknown", reason="stale record")
    now -= 86401
    assert "saved" not in str(view.poll()["nodes"])


def test_preview_and_conflict_are_not_storage_receipts(tmp_path):
    view = history(tmp_path)
    for mode, state, action in [("preview", "ok", "new"), ("apply", "review", "conflict"), ("apply", "ok", "saved")]:
        model.record(tmp_path, "files", input_of(mode=mode, state=state, files=[dict(state=action, name="private")],
                                                payload_bytes=42 if action == "saved" else 0))
        sample = view.poll()
        row = sample["nodes"]["test"]
        assert row["mode"] == mode and row["items"] == 1
        assert row["saved"] == int(action == "saved")
        assert row["conflicts"] == int(action == "conflict")
        assert bool(sample["alerts"]) == (action == "conflict")
        assert "private" not in str(sample)


@pytest.mark.parametrize("bad", [
    b"{}", b"[]", b'{"state":"ok","local":[]}', b'{"state":"closed"}',
    b'{"state":"saved","sha256":"xxx"}', b'{"state":"unknown","state":"partial"}',
    b'{"state":"unknown","payload_bytes":false}', b'{"state":"unknown","payload_bytes":-1}',
    b'{"state":"partial"}{}', b'{"state":"partial"}' + b' ' * results.MAX_INPUT,
    b'{"mode":"preview","files":[],"payload_bytes":3,"state":"ok"}',
    b'{"mode":"apply","files":[{"state":"conflict"}],"payload_bytes":0,"state":"ok"}',
    b'{"mode":"apply","files":[{"state":"new"}],"payload_bytes":0,"state":"ok"}',
    b'{"mode":"preview","files":[{"state":"saved"}],"payload_bytes":0,"state":"ok"}'
], ids=["missing", "array", "list", "receiver", "digest", "duplicate", "bool", "negative",
        "multiple", "oversize", "bytes", "conflict", "unsent", "false-save"])
def test_bad_result_preserves_last_observation(tmp_path, bad):
    path = tmp_path / results.RESULT
    model.record(tmp_path, "files", input_of(state="partial"))
    before = path.read_bytes()
    with pytest.raises(ValueError):
        model.record(tmp_path, "files", BytesIO(bad))
    assert path.read_bytes() == before


def test_reject_mixed_and_tampered_sources(tmp_path):
    path = tmp_path / results.RESULT
    model.record(tmp_path, "files", input_of(state="unknown"))
    with pytest.raises(ValueError):
        model.record(tmp_path, "mqtt", input_of(status="confirmed", seq=1))
    for change in [dict(detail="private"), dict(payload_bytes=True), dict(state="private")]:
        row = results.project("files", {"state": "partial"})
        path.write_text(json.dumps({**row, **change}))
        sample = history(tmp_path).poll()
        assert "private" not in str(sample) and sample["alerts"] == ["test: unreadable"]


@pytest.mark.parametrize("status", ["unknown", "stale", "no_fresh_sample", "stopped", "empty", "ignored", "confirmed"])
def test_mqtt_status_is_a_journal_observation(tmp_path, status):
    model.record(tmp_path, "mqtt", input_of(status=status, last_seq=9 if status != "empty" else 0, sensor="private"))
    example = history(tmp_path).poll()
    assert bool(example["alerts"]) == (status != "confirmed")
    assert ("journal lookup" in terminal(example)) == (status in ("unknown", "empty", "confirmed"))
    assert "private" not in str(example) and "last_seq" not in str(example)


def test_record_and_safe_failure(tmp_path):
    model.record(tmp_path, "mqtt", input_of(status="confirmed", seq=2))
    assert history(tmp_path).poll()["nodes"]["test"]["mode"] == "sample"
    with pytest.raises(ValueError) as refused:
        model.record(tmp_path, "mqtt", input_of(status="private"))
    assert "private" not in str(refused.value)
    assert history(tmp_path).poll()["nodes"]["test"]["mode"] == "sample"

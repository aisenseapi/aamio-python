from contextlib import closing
from types import SimpleNamespace
import sqlite3
import time

import pytest
from aamio_mqtt import sensor as s


@pytest.fixture
def attempt(tmp_path, monkeypatch):
    monkeypatch.setattr(s, "check_route", lambda *args: None)

    def send(seq, timestamp, result):
        def deliver(*args, **kwargs):
            if isinstance(result, BaseException):
                raise result
            return result

        sample = dict(seq=seq, measured_at=timestamp, level_pct=19)
        with closing(s.ledger(tmp_path)) as db:
            return s.forward(SimpleNamespace(send=deliver), db, "tank1", "b", "k", sample)
    return send


OK = {"status": "confirmed", "via": "lan"}


@pytest.mark.parametrize("failure", [
    s.CodedValueError("carry_too_large", "x"),
    s.CodedRuntimeError("carry_not_sent", "x"),
    s.CodedRuntimeError("transport_down", "x"),
])
def test_retry_preserves_both_floors(tmp_path, attempt, failure):
    now = int(time.time())
    assert attempt(1, now-5, OK)["status"] == "confirmed"
    assert attempt(2, now, failure)["status"] == "not_sent"
    assert attempt(2, now-6, OK)["status"] == "stale"
    assert attempt(2, now-2, OK)["status"] == "confirmed"
    rows = s.read_status(tmp_path, "tank1", "k", True)["history"]
    assert [r["status"] for r in rows] == ["confirmed", "not_sent", "confirmed"]
    assert rows[1]["error"] == failure.error_code
    assert len({r["attempt"] for r in rows}) == 3


def test_no_previous_floor(tmp_path, attempt):
    now = int(time.time())
    assert attempt(8, now, s.CodedRuntimeError("carry_not_sent", "x"))["status"] == "not_sent"
    assert s.read_status(tmp_path, "tank1", "k") == {"status": "empty", "last_seq": 0}
    assert attempt(8, now, OK)["status"] == "confirmed"


def test_migration_crash_and_history_window(tmp_path, attempt):
    now = int(time.time())
    with closing(sqlite3.connect(tmp_path/"mqtt-level.sqlite3")) as db, db:
        db.execute("CREATE TABLE levels (sensor TEXT PRIMARY KEY, partner TEXT, seq INTEGER, outcome TEXT)")
        db.execute("INSERT INTO levels VALUES ('tank1', 'k', 4, 'confirmed')")
    with pytest.raises(SystemExit):
        attempt(5, now, SystemExit(1))
    assert attempt(5, now, OK)["status"] == "ignored"
    assert attempt(6, now, s.CodedLookupError("future_error", "x"))["status"] == "unknown"
    assert attempt(6, now, OK)["status"] == "ignored"
    rows = s.read_status(tmp_path, "tank1", "k", True)["history"]
    assert [row["status"] for row in rows] == ["unknown", "unknown", "confirmed"]
    assert rows[-1]["measured_at"] is None
    for i in range(7, 27):
        assert attempt(i, now, OK)["status"] == "confirmed"
    assert len(s.read_status(tmp_path, "tank1", "k", True)["history"]) == 20
    with closing(s.ledger(tmp_path)) as db:
        assert db.execute("SELECT count(*) FROM attempts").fetchone()[0] == 23

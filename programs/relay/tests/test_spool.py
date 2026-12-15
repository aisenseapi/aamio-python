"""The spool cannot authenticate a sender. The two real endpoints do."""
import json
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from aamio import carry, carry_state
from aamio.crypto import Keys
from aamio_relay import spool
from aamio_relay.cli import demo


@pytest.fixture
def pair(tmp_path):
    a, b = Keys.generate(), Keys.generate()
    db = tmp_path / "to.db"
    spool.init(db, b.public)
    return db, a, b


def message(a, b, n=1, size=8, mode=carry.SEALED):
    return carry.write(a, b.public_raw, mode, carry.MESSAGE, 0, b"abcdefgh", n, 123456, bytes(size))


def test_actual_carry_roundtrip():
    assert demo() == {"demo": True, "before_return": "waiting", "sender_after_return": "confirmed",
                      "relay_confirmed": 0}


def test_endpoint_restart_duplicates_and_stray_receipt(pair, tmp_path):
    db, a, b = pair
    reverse = tmp_path / "from.db"
    spool.init(reverse, a.public)
    profile = carry_state.profile(challenge=False, accept_unchallenged=True)
    now = int(time.time())
    sp, rp = str(tmp_path / "a.json"), str(tmp_path / "b.json")
    tx, rx = carry_state.CarryState(a, sp), carry_state.CarryState(b, rp)
    session = tx.one_way(b.public_raw, now + 100)
    raw = tx.send(b.public_raw, session, b"payload", profile)
    mark = carry_state.mark(b.public_raw, session, 1)
    ident = spool.put(db, raw, 120)["id"]
    state, receipt, _ = rx.deliver(spool.read(db, ident), [a.public_raw], profile, 1, now)
    assert state == "accepted"
    tx, rx = carry_state.CarryState(a, sp), carry_state.CarryState(b, rp)
    assert rx.deliver(spool.read(db, ident), [a.public_raw], profile, 2, now)[0] == "duplicate"
    assert len(rx.durable["stored"]) == 1
    edited = receipt[:-1] + bytes([receipt[-1] ^ 1])
    wrong = spool.put(reverse, edited, 120)["id"]
    with pytest.raises(carry.CarryRefused):
        tx.deliver(spool.read(reverse, wrong), [b.public_raw], profile, 3, now)
    assert tx.outcome(mark) == "waiting"
    right = spool.put(reverse, receipt, 120)["id"]
    tx.deliver(spool.read(reverse, right), [b.public_raw], profile, 4, now)
    assert tx.outcome(mark) == "confirmed" and spool.stats(db)["confirmed"] == 0


def test_clock_jump_no_implicit_deletion_or_ttl_refresh(pair, monkeypatch):
    db, a, b = pair
    now = int(time.time()) + 10
    monkeypatch.setattr(spool.time, "time", lambda: now)
    raw = message(a, b)
    item = spool.put(db, raw, 12)
    now += 11
    assert spool.put(db, raw, 500) == item
    now += 1
    assert spool.stats(db)["queued"] == 0
    now += 700000
    before = db.read_bytes()
    assert spool.stats(db)["queued"] == 0 and db.read_bytes() == before
    now -= 700000
    with pytest.raises(ValueError, match="expired_unknown"):
        spool.read(db, item["id"])
    assert spool.inventory(db)[0]["state"] == "expired_unknown"
    now -= 3
    with pytest.raises(ValueError, match="clock_behind"):
        spool.stats(db)
    now += 3
    assert spool.drop(db, item["id"])["state"] == "discarded_unknown"
    assert spool.inventory(db) == []


def test_unsupported_data_wrong_lane_and_bad_length(pair):
    db, a, b = pair
    for raw in [b"x", message(a, b, mode=carry.READABLE), message(b, a), message(a, b)[:-1]]:
        with pytest.raises(ValueError):
            spool.put(db, raw, 60)
    for ttl in (0, 604801, True):
        with pytest.raises(ValueError):
            spool.put(db, message(a, b), ttl)
    assert spool.stats(db)["queued"] == 0


@pytest.mark.parametrize("size", [20, 65431])
def test_bounds(pair, size):
    db, a, b = pair
    count = min(spool.MAX_ITEMS, spool.MAX_TOTAL // (size + spool.MIN_BYTES))
    for i in range(count):
        spool.put(db, message(a, b, i + 1, size), 120)
    with pytest.raises(ValueError, match="queue_full"):
        spool.put(db, message(a, b, count + 1, size), 120)
    assert spool.stats(db)["queued"] == count


def test_copy_corruption_detected(pair):
    db, a, b = pair
    ident = spool.put(db, message(a, b), 100)["id"]
    con = sqlite3.connect(db)
    try:
        with con:
            con.execute("UPDATE spool SET data=?", (message(a, b),))
    finally:
        con.close()
    with pytest.raises(ValueError, match="damaged_copy"):
        spool.read(db, ident)
    with pytest.raises(ValueError, match="damaged_copy"):
        spool.stats(db)


def test_concurrent_duplicate(pair):
    db, a, b = pair
    raw = message(a, b)
    with ThreadPoolExecutor(4) as pool:
        items = list(pool.map(lambda _: spool.put(db, raw, 60), range(8)))
    assert items == [items[0]] * 8 and spool.stats(db)["queued"] == 1


def test_process_restart_export_and_no_overwrite(pair, tmp_path):
    db, a, b = pair
    source, dest = tmp_path / "input", tmp_path / "output"
    source.write_bytes(message(a, b))
    def run(op, *args, rc=0):
        result = subprocess.run([sys.executable, "-m", "aamio_relay", "spool", op, db, *args],
                                capture_output=True, text=True, timeout=10)
        assert result.returncode == rc, result.stderr
        return json.loads(result.stderr if rc else result.stdout)
    assert run("init", "--to=" + b.public, rc=2)["error"] == "FileExistsError"
    item = run("put", source, "--ttl", "300")
    assert run("list") == [item]
    assert run("export", item["id"], dest)["state"] == "exported_unknown"
    assert dest.read_bytes() == source.read_bytes()
    assert run("export", item["id"], dest, rc=2)["error"] == "FileExistsError"
    samples = run("stats")
    assert set(samples) == {"version", "kind", "queued", "confirmed", "observed_at", "state"}
    assert samples["queued"] == 1 and samples["confirmed"] == 0
    assert run("drop", item["id"])["state"] == "discarded_unknown"


def test_checkpoint_commits_expiry_but_monitor_does_not(pair, monkeypatch, tmp_path):
    db, a, b = pair
    now = int(time.time()) + 10
    monkeypatch.setattr(spool, "time", SimpleNamespace(time=lambda: now))
    raw = message(a, b)
    first = spool.put(db, raw, 60)
    second = spool.put(db, message(a, b, 2), 61)
    now += 60
    snapshot = db.read_bytes()
    assert spool.stats(db)["queued"] == 1 and spool.inventory(db)[0]["state"] == "expired_unknown"
    assert db.read_bytes() == snapshot
    now -= 1
    assert spool.stats(db)["queued"] == 2 and spool.read(db, first["id"]) == raw
    now += 1
    assert spool.checkpoint(db) == {"state": "checkpointed", "floor": now, "queued": 1, "expired_unknown": 1}
    snapshot = db.read_bytes()
    now -= 1
    for fn, args in ((spool.stats, ()), (spool.inventory, ()), (spool.checkpoint, ()),
                     (spool.put, (raw, 600)), (spool.read, (first["id"],)), (spool.drop, (first["id"],)),
                     (spool.export, (first["id"], tmp_path / "out"))):
        with pytest.raises(ValueError, match="clock_behind"):
            fn(db, *args)
    assert db.read_bytes() == snapshot and not (tmp_path / "out").exists()
    now += 1
    assert spool.inventory(db) == [dict(first, state="expired_unknown"), second]
    with pytest.raises(ValueError, match="expired_unknown"):
        spool.export(db, first["id"], tmp_path / "out")


@pytest.mark.parametrize("column", ["data", "expires"])
def test_damaged_row_rolls_back_checkpoint(pair, monkeypatch, column):
    db, a, b = pair
    item = spool.put(db, message(a, b), 60)
    con = sqlite3.connect(db)
    try:
        with con:
            con.execute(f"UPDATE spool SET {column}='broken'")
            floor = con.execute("SELECT floor FROM meta").fetchone()[0]
        monkeypatch.setattr(spool, "time", SimpleNamespace(time=lambda: floor + 20))
        for fn, args in ((spool.stats, ()), (spool.inventory, ()), (spool.checkpoint, ()),
                         (spool.read, (item["id"],))):
            with pytest.raises(ValueError, match="damaged_copy"):
                fn(db, *args)
        assert con.execute("SELECT floor FROM meta").fetchone()[0] == floor
    finally:
        con.close()


@pytest.mark.parametrize("fault", ["fsync", "publish", "expiry", "drop"])
def test_export_never_publishes_partial_or_stale_file(pair, tmp_path, monkeypatch, fault):
    db, a, b = pair
    target = tmp_path / "ready.amc"
    now = int(time.time()) + 10
    monkeypatch.setattr(spool, "time", SimpleNamespace(time=lambda: now))
    item = spool.put(db, message(a, b), 60)
    original = spool.os.fsync

    def slow_sync(fd):
        nonlocal now
        assert not target.exists()
        original(fd)
        if fault == "expiry":
            now += 60
        elif fault == "drop":
            spool.drop(db, item["id"])
        elif fault == "fsync":
            raise OSError("simulated")
        else:
            target.write_bytes(b"concurrent owner")

    monkeypatch.setattr(spool.os, "fsync", slow_sync)
    error = {"fsync": OSError, "publish": FileExistsError, "expiry": ValueError, "drop": ValueError}[fault]
    with pytest.raises(error):
        spool.export(db, item["id"], target)
    assert not list(tmp_path.glob(".aamio-*.part"))
    if fault == "publish":
        assert target.read_bytes() == b"concurrent owner"
    else:
        assert not target.exists()
    assert len(spool.inventory(db)) == (0 if fault == "drop" else 1)
    if fault == "expiry":
        now -= 1
        with pytest.raises(ValueError, match="clock_behind"):
            spool.read(db, item["id"])


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal"])
def test_reserved_export_path(pair, suffix):
    db, a, b = pair
    item = spool.put(db, message(a, b), 60)
    with pytest.raises(ValueError, match="reserved_target"):
        spool.export(db, item["id"], str(db) + suffix)
    assert spool.stats(db)["queued"] == 1


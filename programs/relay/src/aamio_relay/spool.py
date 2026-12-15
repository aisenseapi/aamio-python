"""Local spool for opaque carry envelopes. No endpoint identities, new wire format or receipts."""
import hashlib
import os
from contextlib import contextmanager
from pathlib import Path
import sqlite3
import tempfile
import time

from aamio import carry
from aamio.crypto import b64url, is_key, unb64url

MIN_BYTES = carry.SEALED_OUTER + carry.INNER_HEAD + carry.SIGNATURE + carry.MAC
MAX_BYTES = MIN_BYTES + carry.MAX_CONTENT
MAX_ITEMS = 32
MAX_TOTAL = 256 * 1024
MAX_TTL = 604800
FORMAT = "aamio-carry-spool/1"


def _digest(raw, route):
    if not MIN_BYTES <= len(raw) <= MAX_BYTES or raw[:5] != carry.MAGIC + bytes([carry.SEALED]):
        raise ValueError("sealed_carry_required")
    if int.from_bytes(raw[carry.SEALED_OUTER - 2:carry.SEALED_OUTER], "big") != len(raw) - carry.SEALED_OUTER:
        raise ValueError("bad_envelope_length")
    if raw[5:9] != route:
        raise ValueError("wrong_route")
    # A four-byte hint selects a lane. Only the endpoint can authenticate this envelope.
    return hashlib.sha256(raw).hexdigest()


def init(path, public):
    if not is_key(public) or b64url(unb64url(public)) != public:
        raise ValueError("bad_public_key")
    key = unb64url(public)
    try:
        carry.curve_public(key)
    except (RuntimeError, ValueError) as exc:
        raise ValueError("bad_public_key") from exc
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    db = sqlite3.connect(path)
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE meta (format TEXT PRIMARY KEY, route BLOB, floor INTEGER)")
            db.execute("INSERT INTO meta VALUES (?, ?, ?)", (FORMAT, carry.hint(key), int(time.time())))
            db.execute("CREATE TABLE spool (digest TEXT PRIMARY KEY, data BLOB NOT NULL, expires INTEGER NOT NULL)")
    finally:
        db.close()


@contextmanager
def _open(path, *, readonly=False):
    mode = "ro" if readonly else "rw"
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=" + mode, uri=True, timeout=5)
    try:
        with db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN" if readonly else "BEGIN IMMEDIATE")
            row = db.execute("SELECT route, floor FROM meta WHERE format=?", (FORMAT,)).fetchone()
            now = int(time.time())
            if (row is None or not isinstance(row[0], bytes) or len(row[0]) != 4
                    or type(row[1]) is not int or row[1] < 0):
                raise ValueError("bad_database")
            if now < row[1]:
                raise ValueError("clock_behind")
            if not readonly:
                db.execute("UPDATE meta SET floor=? WHERE format=?", (now, FORMAT))
            yield db, now, row[0]
    finally:
        db.close()


def put(path, raw, ttl):
    if type(ttl) is not int or not 1 <= ttl <= MAX_TTL:
        raise ValueError("bad_ttl")
    with _open(path) as (db, now, route):
        digest = _digest(raw, route)
        previous = db.execute("SELECT data, expires FROM spool WHERE digest=?", (digest,)).fetchone()
        if previous:
            if previous[0] != raw or type(previous[1]) is not int or previous[1] < 0:
                raise ValueError("damaged_copy")
            expires = previous[1]
        else:
            count, size = db.execute("SELECT COUNT(*), COALESCE(SUM(length(data)),0) FROM spool").fetchone()
            if count >= MAX_ITEMS or size + len(raw) > MAX_TOTAL:
                raise ValueError("queue_full")
            expires = now + ttl
            db.execute("INSERT INTO spool VALUES (?, ?, ?)", (digest, raw, expires))
        return {"id": digest, "expires": expires, "state": "spooled" if now < expires else "expired_unknown"}


def _validate(digest, raw, expires, route):
    if not isinstance(raw, bytes) or type(expires) is not int or expires < 0:
        raise ValueError("damaged_copy")
    try:
        actual = _digest(raw, route)
    except ValueError as exc:
        raise ValueError("damaged_copy") from exc
    if actual != digest:
        raise ValueError("damaged_copy")


def read(path, digest):
    with _open(path) as (db, now, route):
        previous = db.execute("SELECT data, expires FROM spool WHERE digest=?", (digest,)).fetchone()
        if not previous:
            raise ValueError("not_found")
        raw, expires = previous
        _validate(digest, raw, expires, route)
        expired = now >= expires
    if expired:
        raise ValueError("expired_unknown")
    return raw


def _publish(staged, target):
    # Windows rename fails if the target exists. POSIX rename would overwrite it.
    if os.name == "nt":
        os.rename(staged, target)
    else:
        os.link(staged, target)


def export(path, digest, target):
    """Stage in the destination directory, then publish without replacing an existing file."""
    target = Path(target)
    db_path = Path(path).resolve()
    if target.resolve() in {Path(str(db_path) + suffix) for suffix in ("-journal", "-wal", "-shm")}:
        raise ValueError("reserved_target")
    raw = read(path, digest)
    fd, staged = tempfile.mkstemp(dir=target.parent, prefix=".aamio-", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as handle:
            if handle.write(raw) != len(raw):
                raise OSError("short write")
            handle.flush()
            os.fsync(handle.fileno())
        # A slow device can cross the deadline, or the operator can drop the row during I/O.
        if read(path, digest) != raw:
            raise ValueError("damaged_copy")
        _publish(staged, target)
    finally:
        Path(staged).unlink(missing_ok=True)
    return {"state": "exported_unknown", "bytes": len(raw)}


def drop(path, digest):
    """Explicit operator deletion only. Never delete on clock change, read, export or stats."""
    with _open(path) as (db, _, _):
        if db.execute("DELETE FROM spool WHERE digest=?", (digest,)).rowcount != 1:
            raise ValueError("not_found")
    return {"state": "discarded_unknown"}


def _inventory(db, now, route):
    items = []
    for digest, raw, expires in db.execute("SELECT digest, data, expires FROM spool ORDER BY expires, digest"):
        _validate(digest, raw, expires, route)
        items.append({"id": digest, "expires": expires, "state": "spooled" if now < expires else "expired_unknown"})
    return items


def checkpoint(path):
    """Record the current trusted time in the same transaction as the verified snapshot."""
    with _open(path) as (db, now, route):
        items = _inventory(db, now, route)
        queued = sum(item["state"] == "spooled" for item in items)
        return {"state": "checkpointed", "floor": now, "queued": queued, "expired_unknown": len(items) - queued}


def stats(path):
    with _open(path, readonly=True) as (db, now, route):
        rows = sum(item["state"] == "spooled" for item in _inventory(db, now, route))
        return {"version": 1, "kind": "relay", "observed_at": now, "state": "sampled",
                "queued": rows, "confirmed": 0}


def inventory(path):
    # List identifiers after a restart, without disclosing payloads. Never consumed by Monitor.
    with _open(path, readonly=True) as (db, now, route):
        return _inventory(db, now, route)


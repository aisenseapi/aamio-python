"""Files v2. Identifiers belong to the file agreement, never a carry session."""
import base64
import binascii
import json
import math
import os
from pathlib import Path
import re
import stat
import time
import unicodedata
import uuid

from ..files import digest, name_on_disk, Invalid

MAX_FILE = 1 << 20
CHUNK = 8192
MAX_PARTS = 256
DAY = 86400
ID = re.compile("[0-9a-f]{32}")
HASH = re.compile("[0-9a-f]{64}")
FIELDS = {"id", "name", "size", "sha256", "width", "count", "expires", "sender", "receiver"}


class Refusal(ValueError):
    """Small, public failure code. Local paths and exception messages stay local."""


def require(truth, code="bad_request"):
    if not truth:
        raise Refusal(code)


def key_name(name):
    return unicodedata.normalize("NFC", name).casefold()


def basename(name):
    try:
        return name_on_disk(name)
    except (Invalid, UnicodeError):
        raise Refusal("invalid_name") from None


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf8")


def fingerprint(agreement):
    return digest(canonical(agreement))


def check_fields(data, fields):
    require(isinstance(data, dict) and set(data) == fields)


def valid_hash(value, pattern=HASH):
    require(isinstance(value, str) and pattern.fullmatch(value))


def describe(agreement, sender, receiver, now):
    check_fields(agreement, FIELDS)
    basename(agreement["name"])
    valid_hash(agreement["sha256"])
    valid_hash(agreement["id"], ID)
    require(agreement["sender"] == sender and agreement["receiver"] == receiver, "wrong_partner")
    size, width, count, end = (agreement[k] for k in ("size", "width", "count", "expires"))
    require(all(type(n) is int for n in (size, width, count, end)))
    require(0 <= size <= MAX_FILE and 512 <= width <= CHUNK and count <= MAX_PARTS, "too_large")
    require(count == math.ceil(size / width))
    require(now < end <= now + DAY + 120, "expired")
    return fingerprint(agreement)


def offer(sender, receiver, name, data, width=CHUNK):
    now = int(time.time())
    require(type(width) is int and 512 <= width <= CHUNK)
    item = {"sender": sender, "receiver": receiver, "id": uuid.uuid4().hex, "name": name,
            "size": len(data), "sha256": digest(data), "count": math.ceil(len(data) / width),
            "width": width, "expires": now + DAY}
    describe(item, sender, receiver, now)
    return item


def length(item, index):
    require(type(index) is int and 0 <= index < item["count"], "bad_index")
    return min(item["width"], item["size"] - index * item["width"])


def part(item, index, data):
    start = item["width"] * index
    payload = data[start:start + length(item, index)]
    return {"index": index, "hash": digest(payload), "base64": base64.b64encode(payload).decode("ascii")}


def unpack(item, packet):
    check_fields(packet, {"index", "hash", "base64"})
    expected = length(item, packet["index"])
    encoded = packet["base64"]
    require(isinstance(encoded, str) and len(encoded) == 4 * math.ceil(expected / 3), "bad_length")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise Refusal("bad_base64") from None
    require(len(data) == expected and digest(data) == packet["hash"], "bad_part")
    return data


def plain(info):
    # Include Windows junctions and other reparse points in the exclusion.
    return not (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) &
                stat.FILE_ATTRIBUTE_REPARSE_POINT)


def folder(path):
    path = Path(path).absolute()
    for entry in (*reversed(path.parents), path):
        info = entry.lstat()
        require(plain(info) and stat.S_ISDIR(info.st_mode), "unsafe_folder")
    return path.resolve(strict=True)


def directory_id(path):
    info = folder(path).stat()
    return info.st_dev, info.st_ino


def signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def snapshot(path, *, source_file=True):
    """Bounded immutable snapshot. Validate both the opened file and the directory entry."""
    path = Path(path)
    basename(path.name)
    folder(path.parent)
    before = path.lstat()
    require(plain(before) and stat.S_ISREG(before.st_mode), "unsafe_file")
    require(not source_file or before.st_nlink == 1, "multiple_links")
    require(before.st_size <= MAX_FILE, "too_large")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as source:
        # Windows reports different ctime semantics by path and handle.
        # Compare ctime only within each API, all other fields across both.
        opened = signature(os.fstat(source.fileno()))
        require(opened[:4] == signature(before)[:4], "changed")
        data = source.read(MAX_FILE + 1)
        require(signature(os.fstat(source.fileno())) == opened, "changed")
    require(len(data) == before.st_size and signature(path.lstat()) == signature(before), "changed")
    return data


def target_state(root, name, size, sha256):
    """Also refuse case or canonical-name collisions on case-sensitive systems."""
    basename(name)
    matches = [p for p in root.iterdir() if key_name(p.name) == key_name(name)]
    if not matches:
        return "new"
    if len(matches) == 1 and matches[0].name == name:
        try:
            existing = snapshot(matches[0], source_file=False)
        except (OSError, Refusal):
            return "conflict"
        if len(existing) == size and digest(existing) == sha256:
            return "unchanged"
    return "conflict"


def publish(root, item, data):
    """Install once. Never replace an existing file, even if it appeared after the offer."""
    require(len(data) == item["size"] and digest(data) == item["sha256"], "bad_file")
    state = target_state(root, item["name"], len(data), item["sha256"])
    require(state != "conflict", "conflict")
    if state == "new":
        dest = root / item["name"]
        stage = root / ".aamio-files-v2" / (fingerprint(item) + ".partial")
        stage.unlink(missing_ok=True)  # private rebuildable scratch, never the sole copy
        with stage.open("xb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        try:
            if os.name == "nt":
                os.rename(stage, dest)
            else:
                os.link(stage, dest)
        except FileExistsError:
            pass
        finally:
            stage.unlink(missing_ok=True)
    require(target_state(root, item["name"], len(data), item["sha256"]) == "unchanged", "conflict")
    if hasattr(os, "O_DIRECTORY"):
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

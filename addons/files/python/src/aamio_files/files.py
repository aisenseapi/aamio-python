"""Version one of data.files. All paths are local choices, except the checked basename."""
import base64
import binascii
import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile
import uuid

LIMIT = 16 * 1024
RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    prefix + digit for prefix in ("COM", "LPT") for digit in "123456789¹²³"
}


class Invalid(ValueError):
    def __init__(self, reason, fix):
        super().__init__(fix)
        self.reason = reason


def name_on_disk(name):
    if (not isinstance(name, str) or not 1 <= len(name) <= 96
            or not name[0].isalnum() or name.endswith((".", " "))
            or not all(c.isalnum() or c in " ._-" for c in name)
            or name.split(".", 1)[0].rstrip().upper() in RESERVED
            or len(name.encode("utf-8")) > 180):
        raise Invalid("invalid_name", "Use a short filename with letters, digits, spaces, dots, dashes or underscores.")
    return name


def read_bytes(path, limit=LIMIT):
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        # Asked before a stream is made of it: outside Windows a folder opens, and the stream is what fails on it.
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise Invalid("file_limit", f"Select a regular file of at most {limit} bytes.")
        with os.fdopen(descriptor, "rb", closefd=False) as source:
            data = source.read(limit + 1)
    finally:
        os.close(descriptor)
    if len(data) > limit:
        raise Invalid("file_limit", f"Select a file of at most {limit} bytes.")
    return data


def digest(data):
    return hashlib.sha256(data).hexdigest()


def offer(path):
    path = Path(path)
    name = name_on_disk(path.name)
    data = read_bytes(path)
    return {"v": 1, "kind": "offer", "id": uuid.uuid4().hex, "name": name,
            "size": len(data), "sha256": digest(data)}


def inspect(frame):
    if (not isinstance(frame, dict) or set(frame) != {"v", "kind", "id", "name", "size", "sha256"}
            or type(frame["v"]) is not int or frame["v"] != 1 or frame["kind"] != "offer"
            or not isinstance(frame["id"], str) or not re.fullmatch("[0-9a-f]{32}", frame["id"])
            or not isinstance(frame["sha256"], str) or not re.fullmatch("[0-9a-f]{64}", frame["sha256"])
            or type(frame["size"]) is not int or not 0 <= frame["size"] <= LIMIT):
        raise Invalid("invalid_offer", "Request a new version-1 offer of at most 16384 bytes.")
    name_on_disk(frame["name"])
    return frame


def control(kind, agreement):
    return {"v": agreement.get("v", 1), "kind": kind, "id": agreement["id"], "sha256": agreement["sha256"]}


def verify(data, agreement):
    if len(data) != agreement["size"] or digest(data) != agreement["sha256"]:
        raise Invalid("content_changed", "The contents do not match the accepted offer. Make a new offer.")


def pack(path, agreement):
    inspect(agreement)
    data = read_bytes(path)
    verify(data, agreement)
    return dict(control("data", agreement), base64=base64.b64encode(data).decode("ascii"))


def store(agreement, packet, directory):
    inspect(agreement)
    expected = control("data", agreement)
    if (not isinstance(packet, dict) or set(packet) != set(expected) | {"base64"}
            or type(packet.get("v")) is not int or any(packet[k] != v for k, v in expected.items())):
        raise Invalid("wrong_transfer", "Use the data packet for the accepted offer.")
    encoded = packet["base64"]
    if not isinstance(encoded, str) or len(encoded) != 4 * ((agreement["size"] + 2) // 3):
        raise Invalid("bad_length", "Request the complete data packet again.")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as e:
        raise Invalid("bad_encoding", "Request a valid base64 data packet.") from e
    return publish(agreement, data, directory)


def occupied(agreement, directory):
    """Whether something other than the offered file has its name in the directory, so that publish would refuse it.

    Known before anything is asked for. False for the file itself, and for one that cannot be read now, as while a sync
    program holds it: publish decides that one, as it decides what comes after this."""
    path = Path(directory) / name_on_disk(agreement["name"])
    try:
        if not os.path.lexists(path):
            return False
        if path.is_symlink() or not path.is_file():
            return True
        verify(read_bytes(path, agreement["size"]), agreement)
    except Invalid:
        return True
    except OSError:
        pass
    return False


def publish(agreement, data, directory):
    """Publish verified bytes without overwriting a different file, for direct and external transfers."""
    verify(data, agreement)
    name_on_disk(agreement["name"])
    directory = Path(directory).resolve(strict=True)
    destination = directory / agreement["name"]
    # Link a complete, flushed file into place; publishing must never replace an existing name.
    fd, temporary_name = tempfile.mkstemp(dir=directory, prefix=".aamio-")
    stage = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        try:
            if os.name == "nt":
                # Windows rename is no-replace and also works on FAT and exFAT.
                os.rename(stage, destination)
            else:
                os.link(stage, destination)
        except FileExistsError:
            pass
        if destination.is_symlink() or not destination.is_file() or read_bytes(destination, max(LIMIT, len(data))) != data:
            raise Invalid("name_in_use", "Check the destination file or choose another folder. No file was overwritten.")
        # Flush the directory entry where supported, before producing a receipt.
        if hasattr(os, "O_DIRECTORY"):
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        stage.unlink(missing_ok=True)
    return {"path": str(destination), "receipt": control("saved", agreement)}

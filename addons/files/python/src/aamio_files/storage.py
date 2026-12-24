"""Format 3. Only the terminal host can select a store or move encrypted bytes."""
import contextlib
import os
from pathlib import Path
import secrets
import stat
import time

from nacl.exceptions import CryptoError
from nacl.secret import SecretBox

from . import files, storage_http
from .storage_http import HASH, HEX_ID, SECONDS, StorageError, object_id, seconds_for

LIMIT = 16 * 1024 * 1024
PROVIDERS = (*storage_http.PROVIDERS, "folder")
OVERHEAD = SecretBox.NONCE_SIZE + SecretBox.MACBYTES


def selected(option=None):
    provider = option if option is not None else os.environ.get("AAMIO_BIG_FILES_STORAGE", "aisense")
    if provider not in (*PROVIDERS, "off"):
        raise StorageError("Choose aisense, custom, webdav, folder or off with --big-files-storage.")
    return provider


def allowed(provider, partner_key, once):
    return provider in PROVIDERS and (once or (
        provider == os.environ.get("AAMIO_BIG_FILES_STORAGE", "aisense")
        and bool(partner_key) and partner_key == os.environ.get("AAMIO_STORAGE_PARTNER_KEY")))


class Folder:
    """The user selects the local shared directory. Only an opaque filename crosses the wire."""
    provider = "folder"

    def __init__(self, seconds=SECONDS):
        root = Path(os.environ.get("AAMIO_STORAGE_DIR", ""))
        if (not root.is_absolute() or any(ord(c) < 32 or ord(c) == 127 for c in str(root))
                or root.is_symlink() or not root.is_dir()):
            raise StorageError("Set AAMIO_STORAGE_DIR to the absolute path of an existing folder that is not a symbolic link.")
        self.root = root.resolve(strict=True)
        self.host = str(self.root)
        self.seconds = seconds

    def upload(self, blob, sha256):
        name = secrets.token_hex(16)
        path = self.root / name
        made = False
        # Publish under a fresh name only. Wait for the full write before announcing it.
        try:
            with path.open("xb") as out:
                made = True
                out.write(blob)
                out.flush()
                os.fsync(out.fileno())
        except OSError:
            # A disk that filled up: the part that was written is nobody's, and would be synced to everyone.
            if made:
                with contextlib.suppress(OSError):
                    path.unlink()
            raise StorageError("Could not write the encrypted file to the shared folder.") from None
        return name

    def download(self, name, sha256, length):
        """The object once it is whole. A sync program may bring it late, hold it while it writes, put another file in
        its place, or give it its full size before its bytes, so until the time is out all of that is not yet."""
        path = self.root / object_id(self.provider, name)
        until = time.monotonic() + self.seconds
        while True:
            why = f"The file in the shared folder was not fully synced after {self.seconds} s."
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_size > length:
                    raise StorageError("The file in the shared folder is not the one that was uploaded.")
                if info.st_size == length:
                    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
                    with os.fdopen(os.open(path, flags), "rb") as source:
                        same = os.path.samestat(info, os.fstat(source.fileno()))
                        blob = source.read(length + 1) if same else b""
                    if files.digest(blob) == sha256:
                        return blob
                    why = "The encrypted file in the shared folder has the wrong checksum."
            except FileNotFoundError:
                pass
            except OSError:
                why = "Could not read the encrypted file from the shared folder."
            if time.monotonic() >= until:
                raise StorageError(why)
            time.sleep(0.25)

    def delete(self, name):
        """False: the owner cleans up the shared folder."""
        return False


def destination(provider, seconds=SECONDS):
    return Folder(seconds) if provider == "folder" else storage_http.Store(provider, seconds)


def inspect(frame):
    if (not isinstance(frame, dict) or set(frame) != {"v", "kind", "id", "name", "size", "sha256", "provider"}
            or type(frame["v"]) is not int or frame["v"] != 3 or frame["kind"] != "offer"
            or frame["provider"] not in PROVIDERS
            or not isinstance(frame["id"], str) or not HEX_ID.fullmatch(frame["id"])
            or not isinstance(frame["sha256"], str) or not HASH.fullmatch(frame["sha256"])
            or type(frame["size"]) is not int or not files.LIMIT < frame["size"] <= LIMIT):
        raise StorageError("Request a new storage offer of 16385 to 16777216 bytes.")
    files.name_on_disk(frame["name"])
    return frame


def offer(path, provider):
    name = files.name_on_disk(path.name)
    data = files.read_bytes(path, LIMIT)
    return inspect(dict(v=3, kind="offer", id=secrets.token_hex(16), name=name, size=len(data),
                        sha256=files.digest(data), provider=provider))


def already(agreement, directory):
    """The offered file when the directory has it from before, checked as after a transfer. None when it has not, or has
    another file of that name."""
    path = directory / files.name_on_disk(agreement["name"])
    try:
        if path.is_symlink():
            return None
        files.verify(files.read_bytes(path, agreement["size"]), agreement)
    except (OSError, files.Invalid):
        return None
    return {"path": str(path), "receipt": files.control("saved", agreement)}


def pack(path, agreement, store):
    if inspect(agreement)["provider"] != store.provider:
        raise StorageError("The storage is not the one in the accepted offer.")
    data = files.read_bytes(path, LIMIT)
    files.verify(data, agreement)
    key = secrets.token_bytes(SecretBox.KEY_SIZE)
    blob = bytes(SecretBox(key).encrypt(data))
    sha256 = files.digest(blob)
    name = object_id(store.provider, store.upload(blob, sha256))
    return dict(v=3, kind="data", id=agreement["id"], sha256=agreement["sha256"],
                object=name, key=key.hex(), blob_sha256=sha256)


def save(agreement, packet, store, directory):
    if (inspect(agreement)["provider"] != store.provider or not isinstance(packet, dict)
            or set(packet) != {"v", "kind", "id", "sha256", "object", "key", "blob_sha256"}
            or type(packet["v"]) is not int or packet["v"] != 3 or packet["kind"] != "data"
            or packet["id"] != agreement["id"] or packet["sha256"] != agreement["sha256"]
            or any(not isinstance(packet[k], str) or not HASH.fullmatch(packet[k]) for k in ("key", "blob_sha256"))):
        raise StorageError("Request the matching file reference.")
    length = agreement["size"] + OVERHEAD
    blob = store.download(object_id(store.provider, packet["object"]), packet["blob_sha256"], length)
    if len(blob) != length or files.digest(blob) != packet["blob_sha256"]:
        raise StorageError("The encrypted file is incomplete or changed.")
    try:
        data = SecretBox(bytes.fromhex(packet["key"])).decrypt(blob)
    except CryptoError:
        raise StorageError("The encrypted file cannot be authenticated.") from None
    return files.publish(agreement, data, directory)

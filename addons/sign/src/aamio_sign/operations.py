"""Publish and check exact bytes. Only explicit inputs can select a file or a host."""

import hashlib
from html import escape
import os
from pathlib import Path
import stat
from string import Template
import unicodedata
from urllib.parse import urlsplit

from aamio.crypto import b64url
from nacl.signing import SigningKey

from . import signatures, verifyum, web
from .errors import Refused, invalid


KEY_FILE = "aamio-signing-keys.json"
KEY_PATH = "/.well-known/" + KEY_FILE
MAX_PAGE = 16 * 1024 * 1024
PAGE_SECONDS = 60  # a page can be 16 MiB, a key list and a signature are small


def _unreadable(path, exc):
    return invalid("file_unreadable", f"{path} could not be read: {exc.strerror or type(exc).__name__}",
                   "Check the path and that you may read the file.")


def _unwritable(path, exc):
    return invalid("file_not_written", f"{path} could not be written: {exc.strerror or type(exc).__name__}",
                   "Check that the folder exists, that you may write there and that the disk has room.")


def _regular(path):
    try:
        info = path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        raise invalid("file_not_found", f"There is no file {path}", "Check the path and the spelling.") from None
    except OSError as exc:
        raise _unreadable(path, exc) from None
    if not stat.S_ISREG(info.st_mode):
        raise invalid("not_a_file", f"{path} is a folder, a link or a device", "Give the file itself.")
    return info


def _read(path, limit):
    _regular(path)
    try:
        with path.open("rb") as source:
            data = source.read(limit + 1)
    except OSError as exc:
        raise _unreadable(path, exc) from None
    if len(data) > limit:
        raise invalid("file_too_large", f"{path} is larger than the {limit} bytes this can be", "Check that you gave the right file.")
    return data


def _holds(path, data):
    try:
        return _read(path, len(data)) == data
    except Refused:
        return False


def _write(path, data, *, private=False, allow_same=False):
    """Make a new file and never replace one. FileExistsError is for the caller to put into words.

    Only the private key is closed to others. A web server has to be able to
    read what is published, so those files get the permissions a new file has.
    """
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags, 0o600 if private else 0o666)
    except FileExistsError:
        # The same signature and receipt can be retried after an interrupted POST.
        if not (allow_same and _holds(path, data)):
            raise
        return
    except OSError as exc:
        raise _unwritable(path, exc) from None
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
    except OSError as exc:
        # This call made the file, so half of it does not stay in the way of the next try. Half a key was taken for one.
        try:
            path.unlink()
        except OSError:
            pass
        raise _unwritable(path, exc) from None


def _taken(path, option):
    return invalid("output_exists", f"{path} is there already", f"Give a new file with {option}, or move the old one away first.")


def _private(directory):
    if not directory:
        raise invalid("no_home", "There is no home to keep the publisher key in", "Give one with --home DIR before the command.")
    return Path(directory) / "publisher.ed25519"


def _load_private(directory):
    path = _private(directory)
    if not os.path.lexists(path):
        raise invalid("no_publisher_key", "This home has no publisher key",
                      "Run aamio addon sign keygen once in the home you publish from, or point to that home with --home.")
    if os.name == "posix" and _regular(path).st_mode & 0o077:
        raise invalid("publisher_key_open", "Others on this computer can read the publisher key", f"Run chmod 600 {path}")
    seed = _read(path, 32)
    if len(seed) != 32:
        raise invalid("publisher_key_damaged", "The publisher key in this home is damaged",
                      f"Restore {path} from your backup. If this home never had a key that worked, delete that file and "
                      "run aamio addon sign keygen again.")
    return SigningKey(seed)


def export(directory, output=None, *, create=False):
    path = Path(output or KEY_FILE)
    if create:
        private_path = _private(directory)
        if os.path.lexists(path) or path.resolve() == private_path.resolve():
            raise _taken(path, "--out")
        if not path.absolute().parent.is_dir():
            raise invalid("file_not_written", f"The folder for {path} is not there", "Make the folder first, or give another file with --out.")
        private = signatures.generate_key()
        try:
            _write(private_path, bytes(private), private=True)
        except FileExistsError:
            raise invalid("publisher_key_exists", "This home already has a publisher key",
                          "Run aamio addon sign public to write its public key list. For another key, use another home.") from None
    else:
        private = _load_private(directory)
    try:
        _write(path, signatures.key_file(private.verify_key), allow_same=True)
    except FileExistsError:
        raise _taken(path, "--out") from None
    except Refused as exc:
        if create:
            raise invalid(exc.reason, f"The publisher key is made and kept in this home. {exc}",
                          "Run aamio addon sign public --out FILE to write the public key list.") from None
        raise
    return {"status": "created" if create else "exported", "public": str(path),
            "kid": signatures.thumbprint(private.verify_key), "publish_at": KEY_PATH}


def _name(path):
    """The name the folder has for this file, as it is on disk.

    Windows and macOS open addon.zip when somebody types ADDON.ZIP. Others get
    the file under the name it has, so that is the name to sign and to check.
    """
    if os.name == "nt":
        return os.path.basename(os.path.realpath(path))
    try:
        names = os.listdir(path.parent)
    except OSError:
        return path.name
    if path.name not in names:
        def plain(name):
            return unicodedata.normalize("NFC", name).casefold()

        for name in names:
            if plain(name) == plain(path.name) and os.path.samefile(path.parent / name, path):
                return name
    return path.name


def _file_record(path, url):
    if url is not None:
        web.validate_url(url)
    _regular(path)
    digest = hashlib.sha256()
    size = 0
    try:
        with path.open("rb") as source:
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
                size += len(chunk)
    except OSError as exc:
        raise _unreadable(path, exc) from None
    label = {"kind": "url", "url": url} if url else {"kind": "file", "name": unicodedata.normalize("NFC", _name(path))}
    return dict(label, size=size, sha256=digest.hexdigest())


_PROOF_CODES = {"mismatch": 3, "pending": 4, "unavailable": 5}
_PROOF_FIXES = {
    "pending": "The proof is not final yet. Wait a minute and run aamio addon sign verify with the same --verifyum file.",
    "unavailable": "Verifyum could not be reached. Run the same command again later. The receipt file keeps what is needed.",
    "failed": "Verifyum could not make this proof. The signature is still good. Use a new receipt file to try again.",
    "mismatch": "Use the receipt that was made with this .jws. This one belongs to another signature, or its proof does not match.",
    "receipt_error": "Give the receipt file that aamio addon sign create wrote with --verifyum.",
    "receipt_not_written": "The signature is made. Check that the folder for the receipt exists, that you may write there and "
                           "that the disk has room, and run the same command again.",
}


def _proof(result, token, receipt, *, create):
    if receipt is None:
        return result, 0
    call = verifyum.anchor if create else verifyum.check
    try:
        proof = call(hashlib.sha256(token).hexdigest(), len(token), Path(receipt))
    except (ValueError, OSError) as exc:
        proof = {"status": "receipt_not_written" if create and isinstance(exc, OSError) else "receipt_error", "error": str(exc)}
    state = proof["status"]
    result["verifyum"] = dict(proof, receipt=receipt, covers="jws")
    if state == "finalized":
        return result, 0
    # Preserve the signature result but never report overall success if a
    # requested proof failed, is not yet finalized, or could not be fetched.
    result.update(status="proof_" + state, reason="proof_" + state, fix=_PROOF_FIXES[state])
    return result, _PROOF_CODES.get(state, 2)


def create(directory, file, url=None, signature=None, verifyum=None):
    path = Path(file)
    private = _load_private(directory)
    if path.resolve() == _private(directory).resolve():
        raise invalid("publisher_key_as_document", "This is the private publisher key", "Give the file you want to publish. Never publish this one.")
    record = _file_record(path, url)
    token = signatures.sign(private, record).encode("ascii")
    destination = Path(signature) if signature else path.with_name(_name(path) + ".jws")
    try:
        _write(destination, token, allow_same=True)
    except FileExistsError:
        raise invalid("signature_exists", f"{destination} is there already and holds something else",
                      "If the file has changed since it was signed, delete the old .jws and sign again. "
                      "Use --signature to keep both.") from None
    result = {"status": "signed", "signed": True, "record": record, "signature": str(destination),
              "kid": signatures.thumbprint(private.verify_key)}
    return _proof(result, token, verifyum, create=True)


def _publisher(domain, public):
    if (domain is None) == (public is None):
        raise invalid("publisher_required", "Say whose signature you expect",
                      "Give either --domain DOMAIN from your own records, or --public FILE with a key list you trust.")
    if domain is None:
        return {"public": public}, signatures.load_jwks(_read(Path(public), signatures.MAX_JWKS))
    domain = web.validate_domain(domain)
    try:
        raw = web.fetch("https://" + domain + KEY_PATH, signatures.MAX_JWKS)
    except web.Absent as exc:
        raise Refused("no_key_list", "no_key_list", f"{domain} has no key list at {KEY_PATH}",
                      "Check the domain. If it is right, the publisher has not published a key list there, and the signature cannot be checked.",
                      http_status=exc.http_status) from None
    return {"domain": domain}, signatures.load_jwks(raw)


def _no_signature(where, **facts):
    return Refused("no_signature", "no_signature", f"There is no signature at {where}",
                   "Get the .jws from the publisher and keep it beside the file, or say where it is with --signature.", **facts)


def _local_signature(path):
    try:
        return _read(path, signatures.MAX_JWS + 2)
    except Refused as exc:
        if exc.reason == "file_not_found":
            raise _no_signature(path) from None
        raise


def _page(target, signature):
    web.validate_url(target)
    if signature is not None:
        raw = _local_signature(Path(signature))
    else:
        # Append to the path, never to a host or a query string.
        parts = urlsplit(target)
        sidecar = parts._replace(path=(parts.path or "/") + ".jws").geturl()
        try:
            raw = web.fetch(sidecar, signatures.MAX_JWS + 2)
        except web.Absent as exc:
            raise _no_signature(sidecar, http_status=exc.http_status) from None
    try:
        content = web.fetch(target, MAX_PAGE, PAGE_SECONDS)
    except web.Absent as exc:
        raise Refused("no_page", "no_page", f"There is no page at {target}", "Check the address.", http_status=exc.http_status) from None
    return raw, {"kind": "url", "url": target, "size": len(content), "sha256": hashlib.sha256(content).hexdigest()}


def _text(token):
    # A byte outside ASCII becomes a character no part of a signature can hold.
    return token.decode("ascii", "replace")


def _report(result, keys, token):
    """A snapshot and a local Web Crypto check. Embed only public material."""
    record = result["record"]
    key = signatures.find_key(keys, result["kid"])
    proof = "Not requested"
    if "verifyum" in result:
        info = result["verifyum"]
        proof = 'Finalized. <a rel="noreferrer" href="' + escape(info["proof_url"]) + '">View the proof</a>'
        if info.get("block_time"):
            proof += "<br>Block time " + escape(info["block_time"])
    instructions = ("Choose a file with the same name and contents." if record["kind"] == "file" else
                    "Choose the original response bytes for the signed URL. A browser may change HTML when saving it.")
    template = Template(Path(__file__).with_name("report.html").read_text(encoding="utf-8"))
    return template.substitute(
        label=escape(record.get("name") or record["url"]), size=f'{record["size"]:,}', digest=record["sha256"],
        publisher=escape(result["publisher"].get("domain", "Local key list")), proof=proof,
        instructions=instructions, kid=result["kid"], x=b64url(bytes(key)), jws=_text(token).rstrip("\r\n")
    ).encode("utf-8")


def verify(target, public=None, domain=None, kid=None, signature=None, url=None, verifyum=None, report=None):
    remote = "://" in target
    if remote and url is not None:
        raise invalid("url_not_needed", "--url is for a local copy of a page", "Give the address alone, or give your copy and --url.")
    if remote:
        web.validate_url(target)
    if report is not None and os.path.lexists(report):
        raise _taken(report, "--report")
    if not remote:
        # What is missing here is said before any site is asked.
        _regular(Path(target))
        token = _local_signature(Path(signature or target + ".jws"))
    publisher, keys = _publisher(domain, public)
    if remote:
        token, record = _page(target, signature)
    else:
        record = _file_record(Path(target), url)
    actual = signatures.verify(_text(token), record, keys, kid)
    result = {"status": "verified", "signature_verified": True, "record": record,
              "publisher": publisher, "kid": actual}
    result, code = _proof(result, token, verifyum, create=False)
    if code == 0 and report is not None:
        try:
            _write(Path(report), _report(result, keys, token))
        except (FileExistsError, Refused) as exc:
            # The signature is good, whether or not a report of it could be written.
            stopped = exc if isinstance(exc, Refused) else _taken(report, "--report")
            return dict(result, **stopped.answer()), stopped.exit_code
        result["report"] = report
    return result, code


def verify_supplied(domain, name, signature, kid=None, text=None, sha256=None, size=None):
    """The MCP tool reads neither local paths nor URLs supplied by a message."""
    if text is not None:
        if not isinstance(text, str) or len(text) > 65536 or sha256 is not None or size is not None:
            raise invalid("invalid_record", "Give the content in one way",
                          "Give text alone, with at most 65536 characters, or sha256 and size.")
        try:
            content = text.encode("utf-8")
        except UnicodeEncodeError:
            raise invalid("invalid_record", "The text has a character that is not Unicode text",
                          "Compute the SHA-256 and the size over the file and give those.") from None
        sha256, size = hashlib.sha256(content).hexdigest(), len(content)
    record = {"kind": "file", "name": unicodedata.normalize("NFC", name) if isinstance(name, str) else name, "size": size, "sha256": sha256}
    signatures.validate_record(record)
    publisher, keys = _publisher(domain, None)
    actual = signatures.verify(signature, record, keys, kid)
    return {"status": "verified", "signature_verified": True, "publisher": publisher, "kid": actual,
            "record": record, "checked": "supplied_text" if text is not None else "supplied_digest"}

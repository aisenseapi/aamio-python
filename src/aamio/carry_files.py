"""Sealed envelopes as files, for a medium that only goes one way: a relay, a USB stick, a folder carried by hand.

aamio carry export seals one message to a partner in a session of its own without a challenge (contract 3, A6.4): one
message, one deadline, so each file stands alone and the order the files arrive in does not matter. aamio carry import
takes such files in, and writes the receipt for each message as a file of its own, which goes back the same way and
confirms the message where it was exported.

A challenge shows that a message is fresh; a deadline does that only as well as the receiver's clock. So a home takes a
file only from a partner it allowed with aamio carry allow, named again with --from at the import, only sealed, and only
while it trusts its clock, as aamio poke clock says.
"""
import hashlib
import json
import os
import tempfile
import time

from . import carry, carry_state, storage
from .crypto import b64url, is_key, unb64url
from .errors import CodedLookupError, CodedRuntimeError, CodedValueError

VALID_DEFAULT, VALID_MIN, VALID_MAX = 86_400, 600, 6 * 86_400
ALLOWED_FILE = "carry-allowed.json"
SUFFIX = ".amc"
# What a file may hold: the largest envelope there is, and one byte more to see that it is larger.
FILE_MOST = carry_state.ENVELOPE_MOST

ENDED = {carry.NOT_STORED: "not_stored", carry.SESSION_UNKNOWN: "session_unknown"}

# The receiver's own words for the refusals a file meets most, with what to do about each. The code is the carrier's.
SAID = {
    "carry_bad_magic": "it is not an aamio envelope",
    "carry_bad_length": "it is not a whole aamio envelope",
    "carry_unknown_mode": "it is not an aamio envelope this aamio can read",
    "carry_not_for_me": "it is sealed to another key, not to this home",
    "carry_open_failed": "it could not be opened with this home's key",
    "carry_unknown_sender": "it is not from a partner named with --from",
    "carry_bad_signature": "its signature does not hold for the partners named with --from",
    "carry_deadline_passed": "its deadline has passed, so it is not taken any more",
    "carry_deadline_too_far": "its deadline lies further ahead than seven days, so this clock or the sender's is wrong",
    "carry_freshness_unknown": "this home does not trust its clock, and a file has only its deadline to show it is fresh. "
                               "aamio poke clock trusted, once the date here is right",
    "carry_counter_reused": "another message has come under the same mark, so this one is refused",
    "carry_receipt_unknown": "it is a receipt for no message this home exported",
    "carry_wrong_direction": "it is in a session this home made itself",
    "carry_session_closed": "its session is closed",
    "carry_rate_limited": "more came from this partner in a minute than the limit, so it waits for the next import",
    "carry_storage_full": "the carrier state holds as much as it may",
    "carry_too_large": "it carries more than a message may",
}


def _profile(trusted=True):
    """The profile every file goes under: sealed, no challenge, and one taken without a challenge (A6.4, B5)."""
    return carry_state.profile(mode="sealed", challenge=False, accept_unchallenged=True, clock_trusted=bool(trusted))


def _partner(runtime, which):
    partner = runtime.partner_by_key(which) if is_key(str(which)) else runtime.partner_by_name(which)
    if partner is None:
        raise CodedValueError("unknown_partner", "unknown partner: %s. Envelopes as files go between partners: aamio partner add NAME KEY first" % which)
    return partner


def _carry(service):
    try:
        return service.carry()
    except carry.CarryRefused as refused:
        raise CodedRuntimeError(refused.code, "%s. Nothing was exported or taken in." % refused) from None


def _allowed(service):
    """b64url key -> {"at": when}: the partners this home takes files from (aamio carry allow)."""
    try:
        return service.config.carry_allowed()
    except CodedRuntimeError:
        raise CodedRuntimeError("carry_allowed_unreadable", "%s in the home's transports folder could not be read, so it is not known "
                                "whom files may come from, and none is taken. Move it away and allow the partners again" % ALLOWED_FILE) from None


# ------------------------------------------------------------------ allowed

def allow(runtime, which):
    """aamio carry allow PARTNER: files from this partner may be taken in, when an import names it with --from."""
    partner = _partner(runtime, which)
    service = runtime.transport_service()
    with service.config.lock:
        allowed = _allowed(service)
        already = partner["key"] in allowed
        if not already:
            allowed[partner["key"]] = {"at": int(time.time())}
            service.config.set_carry_allowed(allowed)
    return {"partner": partner["name"], "key": partner["key"], "allowed": True, "already": already,
            "note": "An import takes files from %s when it names %s with --from as well. Each such message has only its deadline to show it is "
                    "fresh, so this home has to trust its clock. aamio carry revoke %s takes this back." % (partner["name"], partner["name"], partner["name"])}


def revoke(runtime, which):
    """aamio carry revoke PARTNER: no file from this key is taken in any more. A key no longer in the address book can be named too."""
    service = runtime.transport_service()
    partner = runtime.partner_by_key(which) if is_key(str(which)) else runtime.partner_by_name(which)
    key = partner["key"] if partner is not None else (which if is_key(str(which)) else None)
    if key is None:
        raise CodedValueError("unknown_partner", "unknown partner: %s. Name a partner, or the key of one that was allowed" % which)
    with service.config.lock:
        allowed = _allowed(service)
        was = allowed.pop(key, None) is not None
        if was:
            service.config.set_carry_allowed(allowed)
    return {"partner": partner["name"] if partner else None, "key": key, "allowed": False, "was_allowed": was}


def _exported(state):
    """The messages exported here, oldest first: (mark, partner pk, deadline, outbox entry)."""
    rows = []
    for key, entry in state.durable["outbox"].items():
        deadline = state.one_way_deadline(key)
        if deadline is not None:
            rows.append((key, bytes.fromhex(key.split(":")[0]), deadline, entry))
    return rows


def _status(entry, deadline, now):
    if entry["receipt"]:
        return "confirmed"
    if entry["envelope"] is None:
        return "unknown"
    # Past the deadline the receiver takes it no more: it may have been taken before then, with the receipt lost.
    return "waiting" if now <= deadline + carry_state.SKEW else "unknown"


def listing(runtime):
    """aamio carry list: whom files are taken from, and each message exported here with how it stands."""
    service = runtime.transport_service()
    allowed = _allowed(service)
    rows = []
    for key, value in allowed.items():
        partner = runtime.partner_by_key(key)
        rows.append({"partner": partner["name"] if partner else None, "key": key, "since": value.get("at") if isinstance(value, dict) else None,
                     "in_address_book": partner is not None})
    exported = []
    if os.path.exists(service.config.state_path()):
        state = _carry(service)
        now = int(time.time())
        with service.lock:
            for key, pk, deadline, entry in _exported(state):
                partner = runtime.partner_by_key(b64url(pk))
                exported.append({"mark": key, "to": partner["name"] if partner else b64url(pk), "deadline": deadline,
                                 "sha256": entry["sha256"], "status": _status(entry, deadline, now)})
    return {"allowed": rows, "exported": exported,
            "note": "A file is taken in from a partner listed here when an import names it with --from as well. An exported message waits for "
                    "its receipt until its deadline; after that the partner takes it no more, and it is unknown whether it arrived before."}


# ------------------------------------------------------------------ files

def _check_target(target):
    folder = os.path.dirname(os.path.abspath(target)) or "."
    if not os.path.isdir(folder):
        raise CodedValueError("carry_file_folder", "%s is no folder, so nothing was exported. Make it first" % folder)
    if os.path.lexists(target):
        raise CodedValueError("carry_file_exists", "%s is there already, and a file is never written over. Name a new one" % target)
    return folder


def _publish(raw, target):
    """raw as the file target, whole or not at all, and never over a file that is there: written privately beside it as
    .part, synced, and given its name only then. Windows refuses a rename over a file; elsewhere a hard link does, and a
    folder that holds none, as on a FAT memory stick, gets a rename after a last look."""
    folder = _check_target(target)
    fd, staged = tempfile.mkstemp(dir=folder, prefix=".aamio-", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        if storage.is_windows():
            for attempt in range(storage.REPLACE_TRIES):
                try:
                    os.rename(staged, target)
                    break
                except FileExistsError:
                    raise CodedValueError("carry_file_exists", "%s came while this was written, and a file is never written over. Name a new one" % target) from None
                except PermissionError:
                    # A sync client holds the new file for a moment, as Dropbox does.
                    if attempt == storage.REPLACE_TRIES - 1:
                        raise
                    time.sleep(storage.REPLACE_PAUSE)
        else:
            try:
                os.link(staged, target)
            except FileExistsError:
                raise CodedValueError("carry_file_exists", "%s came while this was written, and a file is never written over. Name a new one" % target) from None
            except OSError:
                if os.path.lexists(target):
                    raise CodedValueError("carry_file_exists", "%s came while this was written, and a file is never written over. Name a new one" % target) from None
                os.rename(staged, target)
        storage.sync_dir(folder)
    finally:
        try:
            os.unlink(staged)
        except OSError:
            pass


def _receipt_file(raw, folder):
    """The receipt as a file in folder, named by its sha256. The same message gets the same receipt byte for byte, so a
    copy that is there already is the same file."""
    path = os.path.join(folder, hashlib.sha256(raw).hexdigest() + SUFFIX)
    if not os.path.lexists(path):
        _publish(raw, path)
    return path


# ------------------------------------------------------------------ export

def export(runtime, which, text, out, data=None, answers=None, valid=None):
    """aamio carry export PARTNER TEXT --out FILE: one message sealed to the partner in a session of its own, as a file."""
    from .runtime import check_re, refuse_pair_step

    check_re(answers)
    refuse_pair_step(data)
    partner = _partner(runtime, which)
    pk = unb64url(partner["key"])
    valid = VALID_DEFAULT if valid is None else valid
    if type(valid) is not int or not VALID_MIN <= valid <= VALID_MAX:
        raise CodedValueError("invalid_arguments", "--valid is %d to %d seconds" % (VALID_MIN, VALID_MAX))
    try:
        carry.curve_public(pk)
    except (RuntimeError, ValueError) as error:
        raise CodedValueError("carry_key_unsealable", "%s has a key nothing can be sealed to (%s), so nothing was exported" % (partner["name"], error)) from None
    if not runtime.pokes.clock_trusted():
        # The deadline comes from this clock, and a receiver that trusts its own refuses one that is far off.
        raise CodedValueError("carry_clock_untrusted", "this home does not trust its clock, and a file's deadline comes from it, so nothing was "
                              "exported. aamio poke clock trusted, once the date here is right")
    _check_target(out)
    body = {"from": runtime.keys.hash[:8]}
    if text is not None:
        body["text"] = str(text)
    if data is not None:
        body["data"] = data
    body.update(runtime._conversation(partner["key"], answers))
    content = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(content) > carry.MAX_CONTENT:
        raise CodedValueError("carry_too_large", "the message is %d bytes, and a file carries at most %d, so nothing was exported" % (len(content), carry.MAX_CONTENT))
    service = runtime.transport_service()
    state = _carry(service)
    deadline = int(time.time()) + valid
    try:
        with service.lock:
            session = state.one_way(pk, deadline)
            # One try: the file is the try, and a carrier never takes it up (it is in a session without a challenge).
            envelope = state.send(pk, session, content, _profile(), most=1)
    except carry.CarryRefused as refused:
        raise CodedValueError(refused.code, "%s. Nothing was exported." % refused) from None
    key = carry_state.mark(pk, session, 1)
    digest = hashlib.sha256(envelope).hexdigest()
    sent = {"to": partner["name"], "via": "carry", "mark": key, "sha256": digest, "bytes": len(envelope), "deadline": deadline,
            "status": "waiting", "file": os.path.abspath(out)}
    try:
        _publish(envelope, out)
    except (OSError, CodedValueError) as error:
        raise CodedRuntimeError("carry_file_not_written", "%s could not be written (%s). The message is kept as %s until its deadline: "
                                "aamio carry export --again %s --out FILE writes it" % (out, error, key, key)) from None
    sent["note"] = ("Sealed to %s, signed, and valid until its deadline. Carry the file there; aamio carry import there writes a receipt as a file, "
                    "and importing that here makes it confirmed. aamio carry list says how it stands." % partner["name"])
    archive_error = runtime._archive_sent({"kind": "sent", "at": time.time(), "to": partner["name"], "via": "carry", "profile": None,
                                           "mark": key, "status": "waiting", "body": body})
    if archive_error is not None:
        sent["archive_error"] = archive_error
    result = {"mark": key, "status": "waiting", "sha256": digest, "sealed": True, "via": "carry", "bytes": len(envelope)}
    runtime._trace_safely("sent", runtime._trace_carried, partner["key"], result, body, on=sent)
    return sent


def export_again(runtime, key, out):
    """aamio carry export --again MARK --out FILE: the same bytes again, for a file that went astray. The partner takes a copy as
    a duplicate and gives the same receipt."""
    service = runtime.transport_service()
    if not os.path.exists(service.config.state_path()):
        raise CodedLookupError("carry_mark_unknown", "nothing was exported from this home, so there is no %s" % key)
    state = _carry(service)
    with service.lock:
        found = next(((pk, deadline, entry) for mark, pk, deadline, entry in _exported(state) if mark == key), None)
        if found is None:
            raise CodedLookupError("carry_mark_unknown", "no message exported from this home has the mark %s. aamio carry list shows them" % key)
        pk, deadline, entry = found
        status = _status(entry, deadline, int(time.time()))
        if status != "waiting":
            raise CodedValueError("carry_not_waiting", "%s is %s, so it is not written again%s" % (
                key, status, "" if status == "confirmed" else ": its deadline has passed, and the partner takes it no more. Export it again as a new message"))
        envelope = bytes.fromhex(entry["envelope"])
    _publish(envelope, out)
    partner = runtime.partner_by_key(b64url(pk))
    return {"to": partner["name"] if partner else b64url(pk), "via": "carry", "mark": key, "sha256": entry["sha256"], "bytes": len(envelope),
            "deadline": deadline, "status": "waiting", "file": os.path.abspath(out), "again": True}


# ------------------------------------------------------------------ import

def import_files(runtime, paths, senders, receipts):
    """aamio carry import FILE... --from PARTNER --receipts FOLDER: each file taken in on its own, and a receipt written for each message.

    A message is taken only from a partner named with --from that this home allowed (aamio carry allow). A receipt needs
    only --from: it can do nothing but confirm a message exported from here to that partner. A file that is refused
    changes nothing, and the others go on.
    """
    named = []
    for which in senders:
        partner = _partner(runtime, which)
        if partner["key"] not in (p["key"] for p in named):
            named.append(partner)
    service = runtime.transport_service()
    allowed = _allowed(service)
    if os.path.lexists(receipts) and not os.path.isdir(receipts):
        raise CodedValueError("carry_file_folder", "%s is no folder, so nothing was taken in" % receipts)
    storage.make_private_dir(receipts)
    state = _carry(service)
    profile = _profile(runtime.pokes.clock_trusted())
    known = [unb64url(p["key"]) for p in named]
    by_key = {unb64url(p["key"]): p["name"] for p in named}
    results = [_take(runtime, service, state, profile, known, by_key, set(allowed), path, receipts) for path in paths]
    refused = sum(1 for row in results if row["status"] == "refused")
    unwritten = sum(1 for row in results if "receipt_error" in row)
    return {"files": results, "taken": len(results) - refused, "refused": refused, "receipts_not_written": unwritten}


def _take(runtime, service, state, profile, known, by_key, allowed, path, receipts):
    row = {"file": os.path.abspath(path)}
    try:
        with open(path, "rb") as handle:
            raw = handle.read(FILE_MOST + 1)
    except OSError as error:
        return dict(row, status="refused", error_code="carry_file_unreadable", error="it could not be read (%s)" % error.__class__.__name__)
    row["sha256"] = hashlib.sha256(raw).hexdigest()
    if len(raw) > FILE_MOST:
        return dict(row, status="refused", error_code="carry_bad_length", error=SAID["carry_bad_length"])
    if len(raw) >= 5 and raw[:4] == carry.MAGIC and raw[4] == carry.READABLE:
        return dict(row, status="refused", error_code="carry_file_readable",
                    error="it is signed and not sealed, and only sealed envelopes travel as files")
    try:
        # Read once without the state, so that an ask, a challenge or any other kind changes nothing here.
        got = carry.read(raw, runtime.keys, known)
    except carry.CarryRefused as refused:
        if refused.code == "carry_session_unknown" and refused.unplaced is not None:
            return dict(row, status="refused", error_code="carry_file_bound",
                        error="it is bound to a challenge of a session over a transport, and only messages without one travel as files")
        return dict(row, status="refused", error_code=refused.code, error=SAID.get(refused.code, str(refused)))
    row["from"] = by_key.get(got.sender)
    if got.kind not in (carry.MESSAGE, carry.RECEIPT):
        return dict(row, status="refused", error_code="carry_file_kind",
                    error="it is a step of a session over a transport, and only messages and receipts travel as files")
    if got.kind == carry.MESSAGE and b64url(got.sender) not in allowed:
        return dict(row, status="refused", error_code="carry_sender_not_allowed",
                    error="messages are not taken from %s here. aamio carry allow %s first, if you want them: each such message has only its "
                          "deadline to show it is fresh" % (row["from"], row["from"]))
    try:
        with service.lock:
            outcome, reply, _got = state.deliver(raw, known, profile, time.monotonic(), int(time.time()))
    except carry.CarryRefused as refused:
        row.update(status="refused", error_code=refused.code, error=SAID.get(refused.code, str(refused)))
        written = []
        for pk, answer in getattr(refused, "answers", ()) or ():
            if pk in by_key:
                written.append(_receipt_file(answer, receipts))
        if written:
            row["receipts"] = written
        return row
    if got.kind == carry.RECEIPT:
        body = got.content
        key = carry_state.mark(got.sender, got.session, int.from_bytes(body[9:13], "big"))
        row["mark"] = key
        if body[0] in ENDED:
            return dict(row, status="ended", ended=ENDED[body[0]],
                        note="%s says it did not store that message%s. Export it again as a new message if it is still wanted." % (
                            by_key.get(got.sender), "" if body[0] == carry.NOT_STORED else ", or no longer knows its session"))
        return dict(row, status="confirmed")
    row["mark"] = carry_state.mark(got.sender, got.session, got.counter)
    row["status"] = outcome
    if reply is not None:
        try:
            row["receipt"] = _receipt_file(reply, receipts)
        except (OSError, CodedValueError) as error:
            # The message is kept here, and its sender waits for a receipt that is not there: said, never passed over.
            # The same file again is a duplicate and gives the same receipt.
            row["receipt"] = None
            row["receipt_error"] = ("the message was taken in, and its receipt could not be written (%s). Import the same file again to write "
                                    "it: it is a duplicate then, and gets the same receipt" % (getattr(error, "error_code", None) or error.__class__.__name__))
    return row

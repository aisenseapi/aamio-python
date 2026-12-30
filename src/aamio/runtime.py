"""The runtime: what a sidecar does for an agent so the model never touches a secret.

State lives under AAMIO_HOME (default ~/.aamio):

    key              32-byte seed, hex, mode 600. The runtime's identity.
    partners.json    [{"name": ..., "key": ...}] from the contract. Keys, not addresses.
    scopes.json      [{"name": ..., "key": ..., "address": ...}], mode 600. Scope keys stay here.
                     A scope made here also has "made_here": true, and only its card is signed.
    state.json       open channels (read keys, mode 600), learned peers, tags.
    pokes.json       the pokes for this key while they live, the board's cursor, the doors,
                     whether serve listens and whether this machine's clock is trusted, mode 600.
                     No scope key; see pokes.py.
    contacts.json    the contacts held, at most eight and each for at most an hour, mode 600; see contact.py.
    archive/*.jsonl  decrypted messages and receipts, per channel. The party's own record.

The inbox is a thread with the maximum lifetime. Before it expires the runtime
opens a new one and republishes presence, so partners keep finding it.
"""

import collections
import contextlib
import copy
import errno
import inspect
import json
import os
import queue
import re
import threading
import time
from types import SimpleNamespace

from . import cards, storage
from .client import AamioClient, DEFAULT_HOST, is_instance, is_scope_address, is_scope_key, make_scope_key, normalize_allow, scope_address
from .gate import GateStop, board_advised_bits, describe as describe_seconds, plan as gate_plan, solve as gate_solve, solve_board
from .errors import CodedLookupError, CodedRuntimeError, CodedValueError, SecretInReadable
from .carry import CarryRefused
from .pokes import Pokes, poke_age, poke_tag
from .contact import ContactAuthority, DEFAULT_TEXT as CONTACT_TEXT, DEFAULT_TITLE as CONTACT_TITLE, PREFIX as CONTACT_PREFIX
from .contact import action_key as contact_action_key, fingerprint as contact_fingerprint, reply_address as contact_reply_address, text_digest as contact_text_digest
from .contact import CONTACT_TTL, CONTACTS_MOST, card_knock, contact_fits, contact_left, contact_record, contact_summary
from . import knock as lan_knock
from .knock import reach_of as lan_reach
from .pair import CODE as PAIR_CODE, NUMBER_BYTES as PAIR_NUMBER_BYTES, PAIR_NOTED, PAIR_TEXT, PAIR_TOLD, PAIR_TOLD_WAITING
from .pair import is_pair_id, pair_chosen, pair_confirm, pair_digest, pair_join, pair_message, pair_next, pair_of, pair_offer, pair_read, pair_refuse, pair_reveal, pair_said
from .pair import PAIR_OVER, pair_start, pair_take
from .crypto import Keys, board_delete_signing_input, board_signing_input, check_message, is_envelope, is_key, key_hash, presence_signing_input, sha256hex, thread_signing_input, unb64url

# What asking the transports for what they hold can raise: bindings that cannot be read, or a carrier state that cannot
# be read or was closed after a write that failed. A read says it and goes on with what it can still reach.
CARRY_ERRORS = (RuntimeError, CarryRefused)

INBOX_TTL = 3600
# The board's own default, mirrored here so an ordinary post gets the same
# lifetime whether the field is sent or left out. The board decides; this is a
# copy, and it is the only copy in this client.
BOARD_TTL = 1800
# What a post leaves its inbox: time for the work the board advises and the
# round trip. The board refuses a post that would outlive the inbox when it
# arrives, and the lifetime is in the body the work covers, so it is set before
# the work is done. With nothing left over, a post asked for as long as an inbox
# lives was refused whenever the work took a second (a check of 12 November
# 2026). The same in aamio-php and the Node runtime.
BOARD_POST_MARGIN = 30
# How much longer than the post itself a reply address should live. The poster
# reads answers on their own schedule, and a minute either way is the
# difference between a conversation and a dead end.
ANSWER_MARGIN = 600
# How long a wake round's first answer to a poke may work for a gate, in seconds.
WORKER_WORK_BUDGET = 60
PRESENCE_TTL = 120
PRESENCE_REFRESH = 60
RENEW_BEFORE = 180
# The most one message may be, as the service takes it. The service refuses
# more with 413; this copy is only for asking before a channel is opened for a
# message that could not carry its address.
MESSAGE_MAX_BYTES = 65536


def home_dir() -> str:
    return os.environ.get("AAMIO_HOME") or os.path.join(os.path.expanduser("~"), ".aamio")


def pid_alive(pid):
    """Whether a process with this pid is running, without touching it.

    True is alive, False is proven gone, and None is an answer that proves
    neither. A lock is taken over on False and on nothing else.

    os.kill(pid, 0) asks that on POSIX. On Windows it is TerminateProcess:
    it ended whatever process held the pid, and then reported it as alive.
    A lock file outlives its process and Windows hands pids out again
    quickly, so the process ended was as often somebody else's program as
    an old aamio. There the question goes to OpenProcess instead.

    Every error but the one that says there is no such process used to count
    as gone. An error that says something else says nothing about the process.
    """
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or pid > 0xFFFFFFFF:
        # Zero and below are process groups to kill(), not processes, and a
        # number no system hands out is not a process that is gone.
        return None
    if os.name == "nt":
        return _pid_alive_windows(pid)
    return _pid_alive_posix(pid)


def _pid_alive_windows(pid, kernel32=None, last_error=None):
    """The question as OpenProcess answers it. The two arguments are for a test to stand in for Windows."""
    import ctypes

    if kernel32 is None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        error = (last_error or ctypes.get_last_error)()
        # Access denied means the process is there and not ours to look at.
        if error == 5:
            return True
        # Invalid parameter is the answer for a pid no process holds.
        if error == 87:
            return False
        return None
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code)):
            return None
        return code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


def _pid_alive_posix(pid, kill=None):
    """The question as kill(pid, 0) answers it. The argument is for a test to stand in for the system."""
    try:
        (kill or os.kill)(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return None
    return True


def process_started_at(pid):
    """When the process with this pid started, in Unix seconds, or None where that cannot be asked cheaply.

    A pid is handed out again once its process is gone, so a live pid in a
    lock file is not proof of a live owner. A process that started after the
    lock was written is some other program that got the number.
    """
    try:
        if os.name == "nt":
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.restype = ctypes.c_void_p
            handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return None
            try:
                created, ignored = ctypes.c_ulonglong(), (ctypes.c_ulonglong * 3)()
                if not kernel32.GetProcessTimes(ctypes.c_void_p(handle), ctypes.byref(created), ctypes.byref(ignored, 0), ctypes.byref(ignored, 8), ctypes.byref(ignored, 16)):
                    return None
                # 100 nanosecond steps since 1601.
                return created.value / 1e7 - 11644473600
            finally:
                kernel32.CloseHandle(ctypes.c_void_p(handle))
        with open("/proc/%d/stat" % int(pid), encoding="ascii", errors="replace") as handle:
            ticks = int(handle.read().rsplit(")", 1)[1].split()[19])
        with open("/proc/stat", encoding="ascii", errors="replace") as handle:
            boot = next(int(line.split()[1]) for line in handle if line.startswith("btime "))
        return boot + ticks / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, StopIteration, AttributeError):
        return None


# Homes locked by this process, for a plainer message. The lock on OWNER_LOCK
# keeps out a second runtime in this process as well as in another one.
_LOCKED_HOMES = set()

# The file in a home that the operating system holds locked for its owner.
# aamio-php takes the same lock on the same file.
OWNER_LOCK = "owner.lock"

# The file in a home that an owner started with --monitor writes what it observes of itself to, for aamio status:
# local_status.py has its writer and its reader. Named here because every owner takes an earlier owner's away once it
# holds the home (_settle_local_status).
LOCAL_STATUS = "local-status.json"


# What an HTTP status says about sending the same bytes again.
#
# outbox_retry already had to know this and carried its own list inline. The
# MCP error handler then grew a second answer that disagreed with it: every
# refusal became "change the request", including 429, which is a rate window
# and needs no change at all. Two places knowing the same thing differently is
# how advice ends up contradicting the mechanism meant to act on it.
#
# Deterministic: the same bytes will be refused again, so repeating is waste.
# Later: nothing about the message is wrong, only the moment.
# Anything else answered by the server is left undecided on purpose. It told us
# it failed, but not whether it had already stored the message.
# 401 and 409 are among them: a signature that does not verify over these
# bytes, a thread that is full, a key that has used up the gate's per_key. The
# service answers each before it stores anything. Left out, a handover answered
# so said the address may have arrived, and retry sent the same bytes to the
# same refusal (a check of 12 November 2026).
SEND_DETERMINISTIC = (400, 401, 403, 409, 410, 413, 415, 422, 428, 501)
SEND_TRY_LATER = (429, 503)

# What a read puts in place of a step of a pairing it passes over, and why. Shared with the weighing, which has to know
# how large what is handed over can be.
PAIR_PASSED = {
    "not_read": "Not a step of a pairing this version reads (%s), so it changes nothing.",
    "not_sealed": "A step of a pairing is taken only sealed, and this one was not, so it changes nothing.",
    "replay": "These bytes came before, so they change nothing.",
    "no_contact": "It names no live contact of this home, so it changes nothing.",
    "not_the_contact": "It is not from the key the contact it names is with, so it changes nothing.",
}
# Answers that prove the message was never stored. The deterministic ones, and a
# rate window, which aamio decides before it reads the body. 503 is deliberately
# not here: it can be a front door that saw nothing or the service failing after
# it had written, and this side cannot tell which.
SEND_NOT_STORED = SEND_DETERMINISTIC + (429,)
# The answer to a message for an inbox whose gate says it is gone, and the message is then not posted. It is the answer
# too when the service stored nothing because the inbox had gone by the time the message came (412). It stands where the
# service's 410 to a write would stand. The service's own words are not passed on: at the gate they say that a first
# message would open a thread there, which is what must not happen.
INBOX_GONE = {"error": "The inbox has closed or expired."}


def _not_json(name):
    """NaN, Infinity and -Infinity are not JSON. json.loads takes them, and the
    Node runtime and aamio-php do not, so a body with one was JSON here and text
    there, and an answer that carried it on was no JSON at all (a check of 12
    November 2026). Raised as a ValueError, it is read as text, as there."""
    raise ValueError("%s is not JSON" % name)


# What a body may be and still be read as JSON, in all three runtimes: every
# number finite and nested at most this deep, the outermost array or object
# counted as one. Anything else is handed over as text. A body nested 5 000
# deep stopped every read of its thread in the Node runtime, and a number such
# as 1e999, which JSON can write and nothing that reads it can hold, came out
# here as Infinity, an answer no strict reader could take, after the cursor had
# moved past it (a security review of 13 November 2026).
BODY_MAX_DEPTH = 64
# How far back from the end of a channel's archive a read looks for a delivery
# an earlier process wrote down and did not get past with its cursor.
ARCHIVE_TAIL_BYTES = 16 * 1024 * 1024
_FLOAT_MAX = 1.7976931348623157e308


def _half_pair(text):
    """Whether a string holds half of a UTF-16 surrogate pair, which UTF-8 cannot carry."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def _segment(key):
    """One step of a path: a member name with half a pair in it is written escaped, so the path can be printed."""
    key = str(key)
    return json.dumps(key)[1:-1] if _half_pair(key) else key


def unfit_json(value, limit=BODY_MAX_DEPTH):
    """(path, what) for the first part of value no reader can hold, in document order, or None.

    what is "not finite" for a number such as 1e999, or an integer beyond what
    a double holds, which the other two runtimes read as infinite, "too deep"
    for arrays and objects nested deeper than limit, and "half a pair" for a
    string or member name with half of a UTF-16 surrogate pair in it, as
    "\\ud800" decodes to: JSON can write it, UTF-8 cannot carry it, and a byte
    budget that measured it stopped the read (the release check of 14 November
    2026). The path names keys and indices with dots, and is "" for value
    itself.
    """
    stack = [(value, "", 0)]
    while stack:
        node, path, level = stack.pop()
        if isinstance(node, str):
            if _half_pair(node):
                return path, "half a pair"
            continue
        if isinstance(node, bool) or node is None:
            continue
        if isinstance(node, float):
            if node != node or node in (float("inf"), float("-inf")):
                return path, "not finite"
            continue
        if isinstance(node, int):
            if abs(node) > _FLOAT_MAX:
                return path, "not finite"
            continue
        if isinstance(node, (dict, list)):
            if level + 1 > limit:
                return path, "too deep"
            items = list(node.items()) if isinstance(node, dict) else list(enumerate(node))
            for key, child in reversed(items):
                where = "%s.%s" % (path, _segment(key)) if path else _segment(key)
                stack.append((child, where, level + 1))
                if isinstance(node, dict):
                    # The member name, where it stands: before its value.
                    stack.append((str(key), where, level + 1))
    return None


def unfit_text(path, what):
    """What is wrong with an argument unfit_json found, as all three runtimes say it."""
    where = path or "arguments"
    if what == "not finite":
        return "%s is a number that is not finite, as 1e999 is: JSON can write it, and nothing that reads it can hold it" % where
    if what == "half a pair":
        return "%s holds half of a UTF-16 surrogate pair, as \"\\ud800\" is: JSON can write it, and UTF-8 cannot carry it" % where
    return "%s is nested deeper than %d: a reader hands a message nested that deep over as text" % (where, BODY_MAX_DEPTH)


# What to do after a stop at the budget. A stop before the first post sent
# nothing, and one after a 428 left a refusal: neither is in the outbox to be
# sent again, so the advice is to do the same where the work has the time it
# needs. It told everyone that aamio outbox retry sends the stored bytes, which
# it does not do for either (a review of 14 November 2026). A retry of a
# message whose earlier attempt is still open says otherwise, with its id.
BUDGET_FIX = "Do it again from the command line, where the work has the time it needs: the command line is not held to the time of a tool call."

PER_KEY_WHY = "a gate that requires per_key needs allow: messages are counted per signing key, and a channel without allow also takes writes nobody signed, which per_key cannot count"


def per_key_fix(names):
    """What to do about per_key without allow, with a name from the address book where there is one.

    The service's advice for such a gate is allow ["*"], a list of keys. Here
    allow takes partner names, and "*" was looked up as one and answered
    unknown_partner (a review of 13 November 2026). As the Node runtime and
    aamio-php say it.
    """
    named = next((str(name) for name in names if name), None)
    if named is None:
        return "Add the partners who may write to the address book first, with aamio partner add NAME KEY (aamio_partner_add over MCP), and name them in allow."
    # As JSON writes it, and on the command line only a name no shell changes: a
    # name with a space or a quote was given unquoted, and was not one argument
    # or not JSON (a review of 14 November 2026).
    # And as --allow=NAME: a name that starts with a hyphen was read as an option, so it goes as --allow=NAME, which every parser takes whole (a review of 14 November 2026).
    if re.fullmatch(r"[A-Za-z0-9._-]+", named):
        line = "--allow=%s on the command line" % named
    elif "," in named:
        line = "on the command line --allow takes names apart at commas, so this one is named over MCP"
    else:
        line = "--allow on the command line with the name quoted as your shell quotes it"
    return "Name the partners who may write in allow, as allow: %s over MCP, or %s, and open the channel again." % (json.dumps([named], ensure_ascii=False), line)


def body_json(text):
    """A body's JSON, or ValueError when it is to be read as text: not JSON, a number that is not finite, or too deep."""
    try:
        parsed = json.loads(text, parse_constant=_not_json)
    except RecursionError:
        raise ValueError("nested deeper than the decoder goes") from None
    if unfit_json(parsed) is not None:
        raise ValueError("a number that is not finite, half a surrogate pair, or nested deeper than %d" % BODY_MAX_DEPTH)
    return parsed


def _quietly(log):
    """The caller's logger, as one whose failure costs the log line and nothing else.

    A note made after the cursor was written down called a logger that
    failed, and the failure threw out of the read, which then handed over
    nothing of what it had passed (the release check of 14 November 2026).
    """
    def logged(line):
        try:
            log(line)
        except Exception:
            pass
    return logged


def send_advice(outcome, status):
    """(retryable, fix) for one send outcome. retryable is about the same
    stored bytes, and is never a permission to repeat something automatically.

    False  the same message will fail the same way
    True   the message is fine; the moment was not
    None   it cannot be decided from what we know
    """
    if outcome == "never_sent":
        return False, (
            "Nothing left this machine for this message, so it was not delivered and will not be: the error says what "
            "stopped it. Put that right, then send it as a new message. There is nothing to retry."
        )

    if outcome == "unknown":
        return None, (
            "No answer came back, so this message may already have been delivered. Keep its message_id. "
            "aamio_pending lists what has no settled outcome on this machine; it does not confirm delivery, "
            "and nothing here can, because the address it went to is not yours to read. Do not pass the "
            "message_id to aamio_send and do not compose a replacement. An approved retry sends the stored "
            "bytes again: aamio_outbox_retry with this id, or aamio outbox retry --id on the command line."
        )

    if status in SEND_TRY_LATER:
        return True, (
            "aamio declined this for now, not because of the message: %d is a rate window or a busy service. "
            "Do not change the content. Wait, then send the stored message again through the runtime's outbox "
            "retry rather than composing a new one." % status
        )

    if status == 410 and outcome == "refused":
        return False, (
            "The inbox at that address has closed or expired, or was never opened, so the message was not delivered and "
            "will not be. Send it as a new message: to the partner by name once they are online, or to a new address "
            "from the owner. There is nothing to retry."
        )

    if status in SEND_DETERMINISTIC:
        return False, (
            "aamio refused this and will refuse the same bytes again. Read the error, correct the request, and "
            "send the corrected one as a new message."
        )

    return None, (
        "aamio answered %s, which this client does not classify. It may or may not have stored the message "
        "before failing, so treat delivery as unsettled: keep the message_id, read the error, and do not "
        "resend blindly." % status
    )


def refused_once(stop):
    """What a stop after a 428 says: the message went once and was refused, and why it was not sent again.

    Built from the stop's why and fix, which say nothing about the message, and
    never from its reason, which was written for one that had not left. The
    reason was reworded here by replacing one phrase, and a stop that put it
    another way still said it sent nothing (a check of 30 September 2026).
    """
    why = stop.why[:1].upper() + stop.why[1:]

    return "The message went once and the inbox refused it with 428, and it was not sent again. %s. %s" % (why, stop.fix)


def refuse_pair_step(data):
    """data.aamio_pair is a pairing's own, and only poke pair sends it, where the owner's word is said: the other side takes a
    step from this key as this owner's, so one sent by send or board answer would let a model over MCP say the owner's
    yes or no (a review of 12 December 2026)."""
    if isinstance(data, dict) and "aamio_pair" in data:
        raise CodedValueError("reserved_data", "data.aamio_pair is kept for the steps of a pairing, which only aamio poke pair sends (aamio_poke_pair over MCP), "
                              "so nothing was sent")


def _contact_well_formed(row):
    """Whether a row of contacts.json is a contact as one is written, whatever its time left: a row that is no record, or a
    record without what a contact has, says nothing sure of the contacts (a review of 13 December 2026)."""
    if not isinstance(row, dict) or type(row.get("made_at")) is not int or type(row.get("steady")) not in (int, float):
        return False
    return contact_left(row, row["made_at"], row["steady"], row.get("boot")) > 0


def _pair_step_in(entry):
    """Whether a message carries a step of a pairing: one from a key that is a partner now is a late one, and is looked at
    as a step, so it is said as such and is no ordinary message (a review of 13 December 2026)."""
    body = entry.get("body")
    data = body.get("data") if isinstance(body, dict) else None
    return isinstance(data, dict) and "aamio_pair" in data


def _contact_step_in(entry):
    """Whether a message from a partner that came over a transport is looked at for a contact too: a step of a pairing, or
    one that names a poke, as the answer to it does. Over the service every message is. An answer from a key that was a
    partner already came over the transport bound to it, was handed over as any message from that partner, and the
    contact of the poke it answered waited on, so poke pair said it had not been answered (the field test of 13 December
    2026)."""
    body = entry.get("body")
    return _pair_step_in(entry) or (isinstance(body, dict) and isinstance(body.get("post"), str))


class ContactsNotKept(Exception):
    """What a message does to a contact could not be written down: the read takes it again at its next round."""


class SendFailed(RuntimeError):
    """A send that did not end in a stored message.

    outcome is refused when aamio answered and said no, and unknown when no
    answer came back at all. Unknown is not failure: the message may be on
    the other side. The entry stays in the outbox under message_id.
    """

    def __init__(self, outcome, message_id, status, detail, opened=None, trace_error=None, archive_error=None):
        super().__init__("send %s (http %s): %s" % (outcome, status, detail))
        self.outcome = outcome
        self.message_id = message_id
        self.status = status
        self.detail = detail
        # When the message that did not land was the one carrying the address
        # of a channel just opened: the channel is there, and the caller has
        # to be told which, or it is a thread nobody knows about.
        self.opened = opened
        # The trace of this attempt, when it could not be written. A delivery
        # said so on its answer and a failure did not: a command that sends
        # once and exits never fetches attention, and was told of the refusal
        # and not of the trace (a check of 12 November 2026).
        self.trace_error = trace_error
        # And the archive's record of the attempt, when that could not be written.
        self.archive_error = archive_error


def handover_unsettled(outcome):
    """Whether a message that carried a channel's address may be with them, for the words in front of the fix.

    A refusal says the message is not there, and one that never left is not
    there either. Anything else that left may have arrived. "Only the message
    carrying its address did not go" was said of all of them, and of a message
    that was with them it read as leave to open another channel and invite
    again (a check of 12 November 2026).
    """
    return outcome not in ("refused", "never_sent")


def outbox_retryable(entry):
    """Whether sending these same bytes again is the right next move.

    Not the same question as outbox_open, and retry was asking that one. A rate
    window is settled -- the service turned the request away without reading the
    body, so nothing was stored -- and it is also the one refusal whose advice is
    do not change the content, wait, send it again. Retry refused to do the thing
    its own advice asked for.

    A refusal the service will repeat is not here, and a delivery is not here.
    """
    if entry is None:
        return False

    if outbox_open(entry):
        return True

    return (outbox_outcome(entry) == "refused"
            and entry.get("last_status") in SEND_TRY_LATER)


_BOOT = []


def boot_id():
    """The name the machine gives this start of itself, where it gives one, as Linux does, and None elsewhere.

    A contact is held to the start of the machine it was made in. The steady clock begins again at a start, and on a
    machine with no clock of its own the calendar clock goes on from where it was saved, so the two alone could take
    an old contact for a live one."""
    if not _BOOT:
        found = None
        try:
            with open("/proc/sys/kernel/random/boot_id", "rb") as handle:
                said = handle.read(128).decode("ascii", "replace").strip()
            if re.fullmatch(r"[0-9a-f-]{8,64}", said):
                found = said
        except Exception:
            found = None
        _BOOT.append(found)
    return _BOOT[0]


CONTACTS_FULL = ("%d contacts are live in this home, which is the most it holds, so no contact is held for this one: what needs a contact "
                 "waits until one of them ends, the first in %d seconds. %s")


def first_answer_unsent(entry):
    """Whether this is the one first answer to a poke, written down and never sent: no byte of it has left this machine.

    A message that never left is not sent by a retry, since whoever made it makes it again. The first answer to a poke
    cannot be made again: the same words give this entry back, and a new one is never sealed for the poke. So when the
    disk was full as it was about to go, or a gate stopped it, it could never be sent at all, while its own note said
    that aamio outbox retry sends it (found on 11 December 2026, while the Node runtime's answer was built). It is the
    one message a retry sends for the first time.
    """
    return entry is not None and bool(entry.get("action_key")) and outbox_outcome(entry) == "never_sent"


def outbox_open(entry):
    """Whether this message still has something to decide.

    One place, because two places disagreed: pending listed a message and retry
    called the same message settled, in the same runtime, in the same second.
    """
    return outbox_outcome(entry) in ("attempted", "unknown")


def outbox_outcome(entry):
    """Which of five things happened to a send, for a caller deciding whether to replace it.

    Only a stop before the first POST may be called safely unsent. An attempt that was
    answered 500 does not prove the message is absent, and one that was delivered is
    certainly not unsent: both were reported as never sent until 20 September, which
    invites a second copy.
    """
    if entry is None:
        return "not_found"

    status = entry.get("status")

    # Read before the statuses, because a retry sets the status back to working
    # while the first attempt is still with the other side.
    if entry.get("posting") and status == "working":
        return "attempted"

    if status == "delivered":
        return "delivered"

    if status == "unknown":
        return "unknown"

    if status == "attempted":
        # It left this machine and what came back settles nothing.
        return "attempted"

    if status == "refused":
        # The service turned it away without storing it. An earlier attempt that
        # was left open is not undone by any later refusal, and _record_answer
        # keeps that as ever_open; this is the same rule for an entry written by
        # an older version, which had no such field.
        if entry.get("ever_open"):
            return "attempted"

        return "refused" if entry.get("last_status") in SEND_NOT_STORED else "attempted"

    # The flag is set in the moment before the post, so it is the only mark that means
    # bytes were on their way. attempts counts calls to deliver, and the proof of work
    # runs inside one of those: a message still working has attempts 1 and has sent
    # nothing.
    if entry.get("posting"):
        return "attempted"

    if status in ("working", "stopped"):
        return "never_sent"

    if int(entry.get("attempts") or 0) > 0:
        return "attempted"

    return "never_sent"


OUTBOX_NOTES = {
    "never_sent": "nothing had left this machine for it, and nothing will now",
    "attempted": "a send was attempted and its answer does not prove the message is absent, so its outcome stays unknown and nothing here can recall it",
    "delivered": "the service had already stored it when this was dropped; dropping the entry does not unsend it",
    "refused": "the service answered that it refused this one, so it was not stored, but the attempt did leave this machine",
    # refused with 410. The inbox was gone, and a message for one is not stored, so whether an attempt left is not said.
    "gone": "the inbox at that address has closed or expired, so it was not stored, and nothing will be sent now",
    "unknown": "a send was already away when this was dropped, so its outcome stays unknown and nothing here can recall it",
    "not_found": "this outbox has no message with that id, so nothing was dropped and nothing was sent",
}


class WorkDropped(RuntimeError):
    """The proof of work finished after the message was dropped, so nothing was sent.

    Not a failure and not an unknown outcome: the send stopped because this side asked
    it to, through aamio_outbox_forget or close(), and it stopped before the POST.
    """


def _board_code(status):
    """board_unreachable when nothing answered, board_failed when the board said no, as the Node runtime names them."""
    return "board_failed" if status else "board_unreachable"


# A partner's name, as the Node runtime takes it: 1 to 64 characters, none of
# them a control character. This one took any name, and a name with a line
# break in it went into partners.json and into every list that showed it.
PARTNER_NAME = re.compile(r"[^\x00-\x1f\x7f]{1,64}")
# A new partner's name, the same on the command line, over MCP and in a pairing, in all three runtimes: at most 32
# letters, digits, dots, dashes and underscores, with a letter or a digit first. A card's name is one too. A name
# that is in an address book already is left as it is, and can be given again to replace its key.
PARTNER_NAME_NEW = re.compile(r"[^\W_][\w.-]{0,31}")
NEW_PARTNER_NAME = ("a new partner's name is 1 to 32 letters, digits, dots, dashes and underscores, starting with a letter or a digit. "
                    "A name that is in the address book already stays as it is, and is given exactly to replace its key")
# The most partners an address book takes. The inbox names every one of them to the service, which takes a hundred keys
# in one list. With one more the next inbox could not be opened, and nobody reached this home once the old one was over.
MAX_PARTNERS = 100

CHANNEL_TTL_MIN = 30
CHANNEL_TTL_MAX = 3600


def book_is_full(held, so):
    """Why nobody more goes into the address book, and what to do about it. held is how many it has, so what did not happen."""
    return "the address book holds %d partners, and an inbox names at most %d, so %s. Take out one you no longer need with aamio partner remove NAME, then do this again" % (held, MAX_PARTNERS, so)


def check_partner(name, key):
    """A partner's name and key as the three runtimes take them, before anything is opened or written."""
    if not isinstance(name, str) or PARTNER_NAME.fullmatch(name) is None:
        raise CodedValueError("invalid_name", "A partner's name is 1 to 64 characters, with no control characters.")
    if not is_key(key):
        raise CodedValueError("invalid_key", "not a base64url Ed25519 public key of 32 bytes")


def check_channel_ttl(ttl):
    """A channel's lifetime as the service takes it, checked here as in the Node runtime: a whole number of seconds from 30 to 3600.

    600.0 is a whole number, as JSON and the Node runtime have it.
    """
    whole = (isinstance(ttl, int) and not isinstance(ttl, bool)) or (isinstance(ttl, float) and ttl.is_integer())
    if not whole or not CHANNEL_TTL_MIN <= ttl <= CHANNEL_TTL_MAX:
        raise CodedValueError("invalid_ttl", "a channel lives a whole number of seconds from %d to %d" % (CHANNEL_TTL_MIN, CHANNEL_TTL_MAX))


def check_re(answers):
    """re as send takes it: the sha256 of the message it answers, or nothing."""
    if answers is not None and not is_message_hash(answers):
        raise CodedValueError("invalid_re", "re is the sha256 of the message this answers: 64 lowercase hex characters, as read shows it")


def check_scope_name(name):
    """A scope's name as scope new, key, share and remove take it."""
    if not isinstance(name, str) or Runtime.SCOPE_NAME.fullmatch(name) is None:
        raise CodedValueError("invalid_scope", "a scope name is 1 to 64 letters, digits, dots, dashes and underscores, starting with a letter or a digit")


def check_scope_add(name, key=None, address=None):
    """What scope add was given, as far as it can be judged without the home: a name, and a key or an address that fit each other."""
    check_scope_name(name)
    if key is None and address is None:
        raise CodedValueError("invalid_scope", "give the key, to read and post, or the address, to post only")
    if key is not None and not is_scope_key(key):
        raise CodedValueError("invalid_scope", "a scope key is 26 to 64 characters of a-z and 0-9. The 20 character address goes in address")
    if address is not None and not is_scope_address(address):
        raise CodedValueError("invalid_scope", "a scope address is the 20 characters of a-z and 2-7 that go on a post")
    if key is not None and address is not None and scope_address(key) != address:
        raise CodedValueError("invalid_scope", "that key does not give that address, so one of the two is wrong")


def _whole_numbers(value):
    """value with every whole number written as 5.0 made 5, through objects and lists.

    JSON has one kind of number, and JSON Schema and the Node runtime take 5.0
    for the integer 5. Sent on as 5.0, a gate's bits were refused by the
    service, which wants integers, and the channel did not open (a check of
    13 November 2026). For a gate only: data goes on as it was written.
    """
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, dict):
        return {key: _whole_numbers(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_whole_numbers(item) for item in value]
    return value


def check_gate(gate):
    """The shape of a gate, refused here rather than a round trip later, with its whole numbers as integers.

    Only the shape. What the numbers may be is the service's to decide, it decides
    that in one place, and its refusal carries the detail. Duplicating the whole
    rule here would give an agent two answers that can drift apart, and the one it
    could reach without a network would be the wrong one.

    Worth catching before the call because a gate is set once, when the inbox is
    opened, and never changes. A gate that quietly went nowhere leaves an inbox
    open for its whole life without the conditions its owner meant it to have.
    """
    shape = ('A gate is an object with "require", "advise" or both, as in '
             '{"require": {"pow": {"bits": 20}, "per_key": 5}}. require refuses a '
             'write that does not meet it; advise lets the write in and reports on it.')

    if not isinstance(gate, dict):
        raise CodedValueError("invalid_gate", "a gate must be an object, not %s. %s" % (type(gate).__name__, shape))

    unknown = [key for key in gate if key not in ("require", "advise")]

    if unknown:
        raise CodedValueError("invalid_gate", "a gate has no field %s. %s" % (", ".join(sorted(unknown)), shape))

    if not gate:
        raise CodedValueError("invalid_gate", "an empty gate asks for nothing; leave the gate out instead. %s" % shape)

    for key in ("require", "advise"):
        if key in gate and not isinstance(gate[key], dict):
            raise CodedValueError("invalid_gate", "gate.%s must be an object. %s" % (key, shape))

    return _whole_numbers(gate)


def check_label(label):
    """A label for a channel of the caller's own.

    It names the channel in every answer and its file in the archive, so it is
    made of what a file's name may hold and nothing else: a label with a path
    in it put what was read on the channel outside the home (a check of 12
    November 2026). The labels that start with inbox or board are the
    runtime's own channels. The rule and its words are the Node runtime's and
    aamio-php's.
    """
    if not storage.is_safe_label(label):
        raise CodedValueError("invalid_label", "a channel's label is 1 to 64 letters, digits, dots, dashes and underscores, starting with a letter or a digit, and not a name the system keeps for a device: it names the channel's file in the archive")
    if re.match(r"(?:inbox|board)", label, re.IGNORECASE):
        raise CodedValueError("invalid_label", "the label %s is the runtime's own: a label that starts with inbox or board names an inbox or a board inbox. Choose another" % label)


def is_message_hash(value):
    """The sha256 of a message as the service gives it: 64 lowercase hex characters."""
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def arrival(message):
    """What read orders by across its channels: when the message arrived, one without a time last. Python's sort keeps
    the order they came in between equals.

    A read handed the messages over channel by channel, so an answer that came on a board inbox stood apart from the
    rest, and one on an older board inbox apart again (a field report of 22 November 2026).
    """
    at = message.get("at") if isinstance(message, dict) else None
    return (0, at) if isinstance(at, (int, float)) and not isinstance(at, bool) else (1, 0)


def message_shape(body, envelope):
    """What a message was made of, for the trace, without what it said."""
    shape = {
        "bytes": len(envelope.encode("utf-8") if isinstance(envelope, str) else envelope),
        "fields": sorted(body) if isinstance(body, dict) else [],
        "text_chars": len(body["text"]) if isinstance(body, dict) and isinstance(body.get("text"), str) else None,
    }

    for field in ("re", "seen"):
        if isinstance(body, dict) and is_message_hash(body.get(field)):
            shape[field] = body[field]

    return shape


# What a row of the trace may hold, and of what type. trace.json is this
# runtime's own file and is still read as if anyone could have written it: on
# 25 September 2026 a nested field of the wrong type reached the code that
# records a send, after the message had gone, and the caller heard an error
# about a message that was delivered (finding R3 of that evening's review).
TRACE_SENT_FIELDS = {
    "message_id": str, "at": int, "w": str, "status": int, "outcome": str, "seq": int, "sha256": "hash",
    "sealed": bool, "bytes": int, "fields": list, "text_chars": int, "re": "hash", "seen": "hash",
    # The transport a send went over. A send over HTTPS has none.
    "via": str,
}
TRACE_RECEIVED_FIELDS = {
    "at": int, "channel": str, "w": str, "seq": int, "sha256": "hash", "encrypted": bool, "format": str,
    "error": str, "fields": list, "text_chars": int, "re": "hash", "seen": "hash",
}
TRACE_READ_FIELDS = {"sha256": "hash", "seq": int, "w": str, "at": int}
# How many field names a row keeps, and how long a name may be, in characters.
# The names of a message that arrived are its sender's to choose: one message
# of the largest size can carry thousands of them, fifty such from one key were
# megabytes in a file that is written again at every read, and a board inbox
# takes any signed key (found while the Node runtime's trace was built, 12
# November 2026). The fields the three runtimes write are a handful of short
# names, so what is cut is only what was made to be long.
TRACE_FIELDS = 32
TRACE_FIELD_CHARS = 64


def _trace_value(kind, value):
    if kind == "hash":
        return value if is_message_hash(value) else None
    if kind is list:
        if not isinstance(value, list):
            return None
        return sorted(item for item in value if isinstance(item, str) and len(item) <= TRACE_FIELD_CHARS)[:TRACE_FIELDS]
    # type() rather than isinstance(): True is an int to isinstance.
    return value if type(value) is kind else None


def trace_row(row, fields):
    """One row of a trace as this runtime writes it: the fields it knows, each of the type it writes or None."""
    if not isinstance(row, dict):
        return None

    return {name: _trace_value(kind, row[name]) for name, kind in fields.items() if name in row}


def _trace_rows(found, fields, keep, required):
    """Rows as the file held them. A row without what names it, the message id of a send or the hash of what arrived, says nothing and is left out."""
    rows = [trace_row(item, fields) for item in found] if isinstance(found, list) else []

    return [row for row in rows if row is not None and row.get(required) is not None][-keep:]


def normalize_traces(traces, keep, keys):
    """trace.json as this runtime writes it, whatever the file held: a book per key, rows of a known shape, within the bounds."""
    books = {}

    for key, book in (traces.items() if isinstance(traces, dict) else ()):
        if not isinstance(key, str) or not is_key(key) or not isinstance(book, dict):
            continue

        last = trace_row(book.get("last_read"), TRACE_READ_FIELDS)
        books[key] = {
            "sent": _trace_rows(book.get("sent"), TRACE_SENT_FIELDS, keep, "message_id"),
            "received": _trace_rows(book.get("received"), TRACE_RECEIVED_FIELDS, keep, "sha256"),
            "last_read": last if last and last.get("sha256") else None,
            "active": book["active"] if type(book.get("active")) is int else 0,
        }

    for stale in sorted(books, key=lambda k: books[k]["active"])[:max(0, len(books) - keys)]:
        books.pop(stale)

    return books


# The id of a send over a transport is its mark: the partner's key, the session and the counter. Over HTTPS it is "m-"
# and 16 hex digits, so the two are never taken for each other.
CARRIED_ID = re.compile(r"[0-9a-f]{64}:[0-9a-f]{16}:[0-9]+")


def sent_over(row):
    """The transport a send in the trace went over, or None for a send over HTTPS.

    A runtime from before the transports keeps only the fields it knows when it
    writes trace.json again, so via is gone from a row it has written. The row
    is still known by its message id, which over a transport is the mark (the
    release check of 17 November 2026: old and new clients on one home).
    """
    via = row.get("via")
    if isinstance(via, str) and via:
        return via
    message_id = row.get("message_id")
    return "transport" if isinstance(message_id, str) and CARRIED_ID.fullmatch(message_id) else None


def trace_view(book, limit):
    """One counterpart's record, with each message sent next to what came back about it.

    A claim is exact. A verified message from them whose seen names a sha256
    says their runtime read and opened that message, and nothing more: not the
    ones sent before it, not another channel's. The first version read one seen
    as covering every earlier send, so a side channel nobody had read showed as
    read (finding R1). A message nothing names is unknown, never unread.

    A send over a transport is matched the same way, by the sha256 of the
    envelope it carried, which is the sha256 their runtime reads it under.
    """
    sent_rows = [row for row in book.get("sent") or [] if isinstance(row, dict)]
    received_rows = [row for row in book.get("received") or [] if isinstance(row, dict)]
    claimed = {row["seen"] for row in received_rows if is_message_hash(row.get("seen"))}
    answered = {row["re"] for row in received_rows if is_message_hash(row.get("re"))}
    mine = {row["sha256"]: row for row in sent_rows if is_message_hash(row.get("sha256"))}

    def arrived(row):
        # Over HTTPS, the service's answer that it stored the message. A send
        # over a transport has no such answer: it arrived when their runtime
        # gave a receipt before the send answered, or when a message of theirs
        # names it since. Its sha256 is known either way, since it is of the
        # envelope this side wrote.
        digest = row.get("sha256")
        if not is_message_hash(digest):
            return False
        if sent_over(row):
            return row.get("outcome") == "confirmed" or digest in claimed or digest in answered
        return row.get("status") == 201

    delivered = [row for row in sent_rows if arrived(row)]
    no_claim = [row.get("message_id") for row in delivered if row["sha256"] not in claimed]
    sent = []

    for record in sent_rows[-limit:]:
        row = dict(record)
        stored = record.get("sha256") if arrived(record) else None
        row["seen_by_them"] = True if stored is not None and stored in claimed else None
        row["answered_by_them"] = True if stored is not None and stored in answered else None
        sent.append(row)

    received = []

    for record in received_rows[-limit:]:
        row = dict(record)

        for field, as_ in (("re", "answers"), ("seen", "acknowledges")):
            if is_message_hash(record.get(field)):
                ours = mine.get(record[field])
                row[as_] = {"seq": ours.get("seq"), "sha256": ours["sha256"], "at": ours.get("at")} if ours else {"sha256": record[field], "note": "no confirmed send in this record has this sha256"}

        received.append(row)

    return {
        "sent": sent,
        "received": received,
        "no_read_claim": no_claim,
        "note": trace_note(sent_rows, received_rows, delivered, no_claim, claimed - set(mine)),
    }


def trace_note(sent, received, delivered, no_claim, elsewhere):
    """What the record says, in words, and no more than it says.

    A send the service did not confirm is not a send it did not store: the
    answer can be lost after the message was stored. The first version said the
    service stored none of the messages in a trace whose one send had an unknown
    outcome and had been stored all the same, and whoever trusts that sends the
    text again as new bytes, which is a second message. A claim naming such a
    send was put down to a message older than the record or sent from elsewhere.
    R5 of the follow-up review of 25 September 2026.

    A send over a transport has no answer from the service. It has a receipt
    from their runtime, or a claim of theirs that names it, and its sha256 is
    of the envelope the transport carried. Such sends were not recorded at all
    until the exchange over one local network of 16 November 2026 showed that
    seen never named one, and what is said of a send over HTTPS is not said of
    them.
    """
    if not sent:
        return "Nothing sent to them is recorded here."

    carried = [row for row in sent if sent_over(row)]
    named = any(is_message_hash(row.get("seen")) for row in received)
    turned_away = sum(1 for row in sent if not sent_over(row) and row.get("outcome") == "refused" and row.get("status") != 201)
    unsettled = len(sent) - len(carried) - sum(1 for row in delivered if not sent_over(row)) - turned_away
    without_receipt = len(carried) - sum(1 for row in delivered if sent_over(row))

    if not delivered:
        note = "No message here has an answer from the service that confirms it was stored."

        if carried:
            note = "No message here has an answer from the service that confirms it was stored, or a receipt from their runtime over a transport."
    elif not named:
        said = "Nothing from them has named a message of yours as read" if received else "Nothing has come back from them"
        # A transport's profile can be readable, and then not every message is sealed.
        sealed = not any(row.get("sealed") is False for row in sent)
        note = (said + ", so each is unknown, not unread. A client that does not send seen says nothing, and neither does one "
                "that cannot open what it gets" + (": every message here is sealed to their key, so a reader without it sees an "
                                                   "envelope and no text." if sealed else "."))

        if carried:
            note += (" The sha256 of each message is of the bytes that went, byte for byte: what the service stored, or the "
                     "envelope a transport carried; ask them for the sha256 they read.")
        else:
            note += " The sha256 of each message is what the service stored, byte for byte; ask them for the sha256 they read."
    else:
        note = "%d delivered, and their runtime says it read and opened %d of them." % (len(delivered), len(delivered) - len(no_claim))

        if no_claim:
            note += (" For %d there is no claim kept here: that is unknown, not unread, since each message from them names only "
                     "the last of yours it had read when it was written, and this record keeps fifty each way." % len(no_claim))

    if elsewhere:
        note += (" They named %d message(s) this record cannot match to a send %s: older than this record, "
                 "sent from elsewhere, or sent from here without an answer that confirmed it." % (len(elsewhere), "recorded here" if carried else "the service confirmed"))

    if unsettled:
        note += (" For %d no answer settled whether the service stored it, so it may be stored already. Check each one's status "
                 "and outcome first, and if it must go again, retry it from the outbox: the same bytes are marked a replay "
                 "where the first arrived, and new bytes would be a second message." % unsettled)

    if without_receipt:
        note += (" For %d sent over a transport no receipt had come when the send answered, and nothing of theirs names it since. "
                 "aamio transport list says how each stands now. The carrier sends the same bytes again by itself while its tries "
                 "last, and sending the text again would be a second message." % without_receipt)

    if turned_away:
        note += " The service turned away %d; the status of each says why." % turned_away

    if named:
        note += " A claim covers the one message it names. It says their runtime opened it, not that anyone understood it or acted on it."

    return note


class AmbiguousPartner(ValueError):
    """A name that matches two partners apart from upper and lower case, and neither exactly.

    A name used to be matched without regard to case, and the first partner in
    the book won. With Ada and ADA in it, a send to ADA's key, or to ada, went
    to Ada, sealed to Ada's key, and Ada opened a message meant for someone
    else (finding 1 of the review of 9 November 2026, found in the Node runtime
    first). Two such partners is an error now, never a guess.
    """

    error_code = "ambiguous_partner"


def _which_thread(thread):
    """A thread as a receipt's note names it: its instance where it has one, and when it was opened and expires."""
    named = "instance %s, " % thread["instance"] if isinstance(thread.get("instance"), str) else "the one "
    return "%sopened at %s and expiring at %s" % (named, thread.get("created_at"), thread.get("expire_at"))


def _takes_keyword(function, name):
    """Whether function can be called with name as a keyword, asked rather than assumed: anything unclear is a no."""
    try:
        parameter = inspect.signature(function).parameters.get(name)
    except (TypeError, ValueError):
        return False
    return parameter is not None and parameter.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)


def _whole(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _hex64(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def receipt_fault(data, w):
    """Why a service's answer is not a receipt for the thread at w, or None when it is one.

    The v1 schema, the address that was asked for, its times, one line in order
    for every message it counts, and a root its commitment names. The same check
    as aamio-js's and aamio-php's, with the same words.
    """
    if not isinstance(data, dict):
        return "it is not an object"
    if data.get("schema") != "aamio-receipt-v1":
        return "its schema is %s, not aamio-receipt-v1" % json.dumps(data.get("schema"))
    if data.get("w") != w:
        return "it is for %s, not for %s, the address asked for" % (json.dumps(data.get("w")), w)
    for field in ("created_at", "expire_at", "issued_at"):
        if not _whole(data.get(field)) or data[field] < 0:
            return "its %s is not a time" % field
    messages = data.get("messages")
    if not isinstance(messages, list):
        return "it has no list of messages"
    if not _whole(data.get("count")) or data["count"] != len(messages):
        return "it counts %s messages and has %d lines" % (json.dumps(data.get("count")), len(messages))
    previous = 0
    for index, m in enumerate(messages):
        fine = (isinstance(m, dict) and _whole(m.get("seq")) and m["seq"] > previous and _whole(m.get("at")) and m["at"] >= 0
                and _hex64(m.get("sha256")) and (m.get("from") is None or isinstance(m.get("from"), str)))
        if not fine:
            return "line %d is not a message line in order" % (index + 1)
        previous = m["seq"]
    if not _hex64(data.get("root")):
        return "its root is not a sha256 in hex"
    if data.get("commitment") != "sha256:" + data["root"]:
        return "its commitment is not sha256: and its root"
    # The signers are the lines' own: the service lists each key that signed a
    # line, once. One that left a signer out was signed as if nobody had signed,
    # and one without keys ended in TypeError (a review of 10 November 2026).
    keys = data.get("keys")
    if not isinstance(keys, list) or any(not isinstance(key, str) for key in keys) or len(set(keys)) != len(keys):
        return "its keys are not a list of keys"
    signers = {m.get("from") for m in messages if isinstance(m.get("from"), str)}
    if set(keys) != signers:
        return "its keys are not the signers of its lines"
    return None


# One message a channel handed over, as the channel remembers it: the hash of its
# bytes and who signed them, the first 16 hex of sha256 of the key, or - when
# nobody did. The hash alone is of the text, and two signers who both sent "OK"
# made the second a replay of the first (a review of 10 November 2026). ? stands
# beside a hash an earlier version kept without its signer, once that hash is met
# again: who sent it then is not known, and stays not known.
SEEN_FROM = re.compile(r"[0-9a-f]{64}:(?:[0-9a-f]{16}|-|\?)")


def seen_record(digest, from_key):
    """The record of a message handed over: its hash, and the signer it was verified from, or -."""
    return "%s:%s" % (digest, sha256hex(from_key)[:16] if isinstance(from_key, str) and from_key else "-")


def replay_state(channel, digest, from_key):
    """Whether this channel handed these bytes over before from this signer, or unsigned when they are unsigned.

    True when it did, and False when it did not: bytes it handed over from
    another signer make this another message. None when it cannot be told: an
    earlier version kept the hash without its signer, and this signer has no
    record of its own. Taken as a copy, the first answer of another signer with
    the same text was passed over, and taken as new, the same signer's copy was
    acted on twice (a review of 11 November 2026), so it is said as it is.
    """
    if digest is None:
        return False
    if seen_record(digest, from_key) in channel.seen_from:
        return True
    records = [record for record in channel.seen_from if record.startswith(digest + ":")]
    if digest + ":?" in records or (not records and digest in channel.seen):
        return None
    return False


def is_replay(channel, digest, from_key):
    """Whether this is known to be a copy: replay_state, with not known taken as no."""
    return replay_state(channel, digest, from_key) is True


def remember(channel, digest, from_key):
    """A message handed over: its hash, and who it came from.

    A hash an earlier version kept without its signer keeps that, as ?, beside the
    first signer recorded for it, so the next signer with the same bytes is not
    taken for a new one with certainty.
    """
    if digest in channel.seen and not any(record.startswith(digest + ":") for record in channel.seen_from):
        channel.seen_from.add(digest + ":?")
    channel.seen.add(digest)
    channel.seen_from.add(seen_record(digest, from_key))


class Channel:
    def __init__(self, label, read_key, w, expire_at, allow=None, after=0, created_at=None):
        self.label = label
        self.read_key = read_key
        self.w = w
        self.expire_at = int(expire_at)
        self.allow = normalize_allow(allow)
        self.after = int(after)
        # Which thread at this address the cursor and the hashes belong to. A
        # restart can take the thread and a write can open a new one at the
        # same address, counting from one again, and created_at is the only
        # thing that tells the two apart.
        self.created_at = created_at
        # How many seconds the service gave a board inbox opened by this process: None for any other.
        self.opened_for = None
        self.gone = False
        # When the service last said that this thread is there, by the clock of this process. None until it has.
        self.heard = None
        # An inbox is marked muted when it names a key that has left the
        # address book: the removed key can still write to the address it was
        # given until the thread expires. It is read until then for the
        # partners still in the book, and what the removed key writes there is
        # not handed over.
        self.muted = False
        # How many messages the last poll had fetched and left for the next
        # one, because the caller's limit was reached. They are still at the
        # service and the cursor stands before them.
        self.left_waiting = 0
        # Whether the service itself held some back, because the read asked
        # for fewer bytes than the thread holds. A different fact from the
        # one above -- nothing was fetched and left here -- and a count this
        # side never learns, so it is a flag and not a made-up number.
        self.more_at_service = False
        # Whether that was the count this read asked for, reached, rather than
        # its byte budget: the service says more for both.
        self.more_at_limit = False
        self.seen = set()
        # Who sent each hash in seen: a record per message handed over.
        self.seen_from = set()
        self.received = []
        self.observed = {}
        # The thread the observations were read on: the one opened at this time
        # at this address, and expiring at that. A thread opened at the same
        # address after the service restarted is another one, and its receipt is
        # never compared with them.
        self.observed_created_at = None
        self.observed_expire_at = None
        self.observed_instance = None
        # The instance the service names this thread by, given when it was
        # opened. A thread opened again at the same address in the same second,
        # with the same lifetime and list, looked the same in every other field,
        # and a cursor taken from the old one passed over its first messages (a
        # review of 10 November 2026). None until a read names it, and from a
        # service that names none.
        self.instance = None
        # Whether the last poll stopped at its byte budget, as messages are
        # handed over, and left the rest at the service.
        self.stopped_at_budget = False
        # Whether the last poll stopped before a message whose contact or pairing could not be written down.
        self.held_at_step = False
        # The addresses the read under way bound, which it takes back if it fails.
        self.bound_here = None
        # While a read of this channel is under way: the channel as that read
        # found it, or as it last wrote itself down. A save made for another
        # channel writes this, never what the read has done so far.
        self.committed = None
        self.lock = threading.Lock()
        self.poller = None
        self.closed = False

    def forget_thread(self):
        """The cursor belonged to a thread that is not there now. The hashes stay.

        They are what this reader has been handed, whichever thread carried it.
        They used to be cleared here with the cursor, and that lost the replay
        mark at the one moment it is most needed: after the service loses its
        store, every sender whose message went with it sends the same bytes
        again, and a reader that had already acted on them acted twice.
        """
        self.after = 0
        self.created_at = None
        # Under the channel's lock like every other touch of observed. Cleared
        # without it, a reader walking the dictionary would meet a change of
        # size halfway, and a receipt or a domain check runs on another thread.
        self.instance = None
        with self.lock:
            self.observed.clear()
            self.observed_created_at = None
            self.observed_expire_at = None
            self.observed_instance = None

    def to_state(self):
        # seen travels with the channel: without it a restart cannot tell a
        # redelivered message from a new one, and the model may act twice.
        return {"label": self.label, "read_key": self.read_key, "w": self.w, "expire_at": self.expire_at, "allow": self.allow, "after": self.after, "created_at": self.created_at, "instance": self.instance, "gone": self.gone, "muted": self.muted, "seen": sorted(value for value in self.seen if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)), "seen_from": sorted(value for value in self.seen_from if isinstance(value, str) and SEEN_FROM.fullmatch(value))}

    @classmethod
    def from_state(cls, item):
        channel = cls(item["label"], item["read_key"], item["w"], item["expire_at"], item.get("allow"), item.get("after", 0), item.get("created_at"))
        channel.seen = {value for value in item.get("seen") or [] if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)}
        channel.seen_from = {value for value in item.get("seen_from") or [] if isinstance(value, str) and SEEN_FROM.fullmatch(value)}
        channel.gone = item.get("gone") is True
        channel.muted = item.get("muted") is True
        channel.instance = item.get("instance") if isinstance(item.get("instance"), str) else None

        return channel


class Runtime:
    # Files a runtime writes back. One that is there and cannot be read stops
    # the runtime before anything is saved over it: a save is how a broken
    # file becomes a lost one, with the channels, partners or scope keys in it.
    KEPT_FILES = ("partners.json", "scopes.json", "state.json", "outbox.json", "effects.json", "pokes.json", "wake.json")

    # How long close waits for its threads. A poller sits in a long poll of up
    # to twenty seconds, and close does not wait that out: what comes back
    # after it finds the home let go and writes nothing.
    CLOSE_WAIT = 2.0

    def __init__(self, home=None, host=None, tags=None, archive=None, log=None):
        self.home = home or home_dir()
        self.host = host or os.environ.get("AAMIO_HOST") or DEFAULT_HOST
        self.client = AamioClient(self.host)
        self.log = _quietly(log) if log else (lambda line: None)
        self.closed = False
        self.home_released = False
        self.archive_lock = threading.Lock()
        # Deliveries this process wrote to the archive at a read that has not
        # written its cursor past them: a read that failed, or one whose cursor
        # could not be saved, reads them again, and they were written down a
        # second time (the release check of 14 November 2026). As in the Node
        # runtime.
        self.written_down = {}
        # How often a delivery was handed over here with a row an earlier
        # process had written: copies held here that wrote none.
        self.rows_reused = collections.Counter()
        storage.make_private_dir(self.home)
        storage.make_private_dir(os.path.join(self.home, "archive"))
        # The archive is the home's own choice, kept in config.json: keep, off,
        # or so many days. archive=False turns it off for this process, which
        # is what --no-archive does, and archive=True turns it on whatever the
        # home says. It used to be on unless every command said otherwise.
        self.archive_policy = storage.read_policy(self.home)
        self.archive_enabled = self.archive_policy["mode"] != "off" if archive is None else bool(archive)
        self.pruned_at = 0.0
        self.owns_lock = self._take_lock()
        try:
            self._settle_local_status()
            self._load(tags)
            self._tidy()
        except BaseException:
            self._release_lock()
            raise

    def _settle_local_status(self):
        """The local status an earlier owner left is taken away: only ever here, with the home's lock held.

        Its writer is gone, since this process holds the lock, so what the file says is true of no owner. Left
        lying, "stopped" stood under an owner that was started without --monitor, and the counts of an owner that
        was killed read as current under the next one (a review of 14 December 2026). An owner that monitors writes
        its own at once. One try: a file that cannot be removed is left where it is and nothing is said of it. A
        reader never removes anything.
        """
        try:
            os.unlink(self._path(LOCAL_STATUS))
        except OSError:
            pass

    def _tidy(self):
        """What the home needs before the first read: private files, no leftovers, no archive past its lifetime."""
        for path in storage.leftovers(self.home):
            # A write that was interrupted. The file it was to replace is whole,
            # since the rename never happened.
            try:
                os.unlink(path)
            except OSError:
                pass
        for path in storage.tighten(self.home):
            self.log("made private: %s (an older version wrote it with the default mode)" % path)
        if not storage.is_windows():
            # Mode bits cost nothing to read. On Windows it is the access list
            # that decides and reading it starts a shell, so that is left to
            # `aamio doctor` and `aamio init`.
            found = storage.check(self.home)
            for finding in found["findings"][:5]:
                # Who can read the decrypted archive is not a detail to mention
                # once into a logger that may be a no-op. A caller that never set
                # one was told nothing at all about its own folder.
                self._note_trouble(
                    "home",
                    "unsafe",
                    "%s: %s. %s" % (finding.get("path", self.home), finding["problem"], found.get("fix", "")),
                )
        self._prune()

    def _prune_when_due(self):
        """Tidies the archive when an hour has passed since it was tidied last, and no read is giving receipts.

        Never within a read, and never while a read in another thread is
        between its first word on the archive and its return: one read() over
        two channels tidied between them, took the first channel's row and
        still said archived of it (the fifth release check of 14 November
        2026). A tidying that has to wait waits for the next chance. No lock is
        held while it runs, so what it says when it fails can take the
        runtime's own.
        """
        if time.time() - getattr(self, "pruned_at", 0.0) <= 3600:
            return
        book = self._tidy_book()
        if getattr(book["here"], "depth", 0) > 0:
            return
        with book["turn"]:
            if book["open"] > 0 or book["tidying"]:
                return
            book["tidying"] = True
        try:
            self._prune()
        finally:
            with book["turn"]:
                book["tidying"] = False
                book["turn"].notify_all()

    def _tidy_book(self):
        """How deep this thread is in reads, and how many reads are giving receipts, made at first use."""
        book = self.__dict__.get("tidy_book")
        if book is None:
            book = self.__dict__.setdefault("tidy_book", {"turn": threading.Condition(threading.Lock()), "open": 0, "tidying": False, "here": threading.local()})
        return book

    @contextlib.contextmanager
    def _outer_read(self):
        """A read as its caller asked for it: it tidies first, when that is due, and nothing within it tidies.

        The channels it reads one by one, the reads within it and the rows it
        writes are one read for the archive, so what it says of each message
        is so when it returns.
        """
        book = self._tidy_book()
        here = book["here"]
        depth = getattr(here, "depth", 0)
        if depth == 0 and getattr(self, "archive_enabled", False) and getattr(self, "home_released", False) is not True:
            self._prune_when_due()
        here.depth = depth + 1
        try:
            yield
        finally:
            here.depth = depth
            if depth == 0 and getattr(here, "receipts", False):
                here.receipts = False
                with book["turn"]:
                    book["open"] -= 1
                    book["turn"].notify_all()

    def _giving_receipts(self):
        """From here until the outer read returns, what it says of the archive is to stay so: tidying waits."""
        book = self._tidy_book()
        here = book["here"]
        if getattr(here, "depth", 0) == 0 or getattr(here, "receipts", False):
            return
        with book["turn"]:
            while book["tidying"]:
                book["turn"].wait()
            book["open"] += 1
        here.receipts = True

    def _prune(self):
        policy = getattr(self, "archive_policy", None) or storage.DEFAULT_POLICY
        if not self.archive_enabled or not (policy.get("days") or policy.get("max_mb")):
            return
        self.pruned_at = time.time()
        taken = set()
        try:
            with self.archive_lock:
                try:
                    gone = storage.prune(self.home, policy, taken=taken)
                finally:
                    # What the end of each file held may be gone with it, and
                    # with it a row this process wrote at a read whose cursor
                    # was not written: the next read looks in the file again
                    # (the third release check of 14 November 2026). So also
                    # when the tidying stopped part way.
                    self.__dict__.pop("archive_before", None)
                    self.__dict__.get("written_down", {}).clear()
        except (OSError, ValueError) as error:
            # What went before it stopped went: said on the messages waiting
            # for a read, as a tidying that went through says it (the seventh
            # release check of 14 November 2026). Taken holds only the records
            # of files written again or removed.
            self._receipts_taken(taken)
            # The archive keeps growing, in plain text, and the policy that was
            # meant to bound it did not run. Worth hearing about once per reason.
            self._note_trouble(
                "archive",
                "unpruned",
                "the archive was not pruned: %s: %s. It keeps growing, and what is in it stays readable to whoever can read this folder."
                % (error.__class__.__name__, error),
            )
            return
        self._receipts_taken(taken)
        if gone["removed"]:
            self.log("archive: %d record(s) past their lifetime removed" % gone["removed"])

    # A message the listener has taken in and said is archived waits in the
    # queue, or in held_back, until a read hands it over. A tidying in the
    # meantime may take its row by the archive's own rules: the message then
    # says so, archived false and archive_tidied true, and the row is not
    # written back. Handed over saying archived, it had no row behind it (the
    # sixth release check of 14 November 2026).

    @staticmethod
    def _receipt_key(entry):
        return (entry.get("w"), entry.get("seq"), entry.get("sha256"))

    def _hold_receipts(self, entries):
        """Messages the listener has in hand and has said are archived, kept in mind until they are handed over."""
        with self.lock:
            waiting = self.__dict__.setdefault("waiting_receipts", {})
            for entry in entries:
                if isinstance(entry, dict) and entry.get("archived") is True:
                    waiting.setdefault(self._receipt_key(entry), []).append(entry)

    def _release_receipt(self, entry):
        """A message handed over, or not handed over at all: it is no longer waiting."""
        with self.lock:
            waiting = self.__dict__.get("waiting_receipts") or {}
            key = self._receipt_key(entry)
            held = [e for e in waiting.get(key, []) if e is not entry]
            if held:
                waiting[key] = held
            else:
                waiting.pop(key, None)

    def _receipts_taken(self, taken):
        """What a tidying took of the rows that messages waiting to be handed over say are there, said on them."""
        if not taken:
            return
        with self.lock:
            waiting = self.__dict__.get("waiting_receipts") or {}
            for key in taken:
                for entry in waiting.pop(key, []):
                    entry["archived"] = False
                    entry["archive_tidied"] = True

    def _load(self, tags):
        self.keys = self._load_or_create_keys()
        self.partners = self._load_json("partners.json", [])
        self.scopes, self.scopes_aside = self._usable_scopes(self._load_json("scopes.json", []))
        state = self._load_json("state.json", {})
        self.tags = tags if tags is not None else state.get("tags") or [t for t in (os.environ.get("AAMIO_TAGS") or "").split(",") if t]
        self.peers = dict(state.get("peers") or {})          # write address -> partner key
        self.channels = {}
        for item in state.get("channels") or []:
            channel = Channel.from_state(item)
            if channel.expire_at > time.time():
                held = self.channels.get(channel.label)
                if held is not None:
                    if held.expire_at > channel.expire_at:
                        self._retire_channel(channel)
                        continue
                    self._retire_channel(held)
                self.channels[channel.label] = channel
        self.outbox = self._load_json("outbox.json", {})
        self.effects = self._load_json("effects.json", {})
        # What was sent to each key and what came back, as hashes and shapes,
        # never content. Not a kept file: a trace that cannot be read is a
        # trace that starts again, not a reason to stop. And read field by
        # field, as if anyone could have written it (R3).
        self.traces = normalize_traces(self._load_json("trace.json", {}), self.TRACE_KEEP, self.TRACE_KEYS)
        self.gates = {}                                       # write address -> the gate it was opened with
        # Anything still pending was in flight when the last process stopped.
        # Whether it reached aamio is unknown, and it stays unknown until
        # somebody looks. Retrying is a decision, not a default.
        for entry in self.outbox.values():
            # A step of a pairing written to the outbox and never handed to
            # deliver, which counts the attempt and writes the entry again before
            # the post: nothing left this machine, as the Node runtime reads it.
            # Read as unknown, it stood open beside a later try of the same step,
            # and the pairing could take it for the one to send again, as a new
            # message (a review of 13 December 2026).
            if (entry.get("pair_id") and entry.get("status") == "sending" and type(entry.get("attempts")) is int and entry["attempts"] == 0
                    and not entry.get("posting") and not entry.get("ever_open")):
                entry["status"] = "stopped"
                entry["note"] = "the process stopped after the message was written to the outbox and before it was sent, so nothing left this machine"
            # A post that happened is history, and a retry rewrites the status, so
            # the flag carries it instead. Without this an entry that came back as
            # unknown or refused reported never_sent while its retry did the work.
            if entry.get("status") in ("sending", "unknown", "refused", "delivered"):
                entry["posting"] = True

            if entry.get("status") == "sending":
                entry["status"] = "unknown"
                entry["note"] = "the process stopped while this was in flight"
            # The proof of work comes before the post, so work that never
            # finished was never sent. It used to stay working for good, with
            # nothing working on it, and the outcome promised to the caller
            # never came.
            #
            # Unless it is a retry. Then an earlier attempt already left this
            # machine, posting says so, and the unfinished work changes nothing
            # about it: the outcome is the one the first attempt left behind.
            # Calling that stopped, and offering to send again, asks for a second
            # copy of a message that may already be there.
            elif entry.get("status") == "working":
                if entry.get("posting"):
                    entry["status"] = "unknown"
                    entry["note"] = "the process stopped while a retry was doing its proof of work. An earlier attempt had already left this machine and its answer never came, so the outcome is still unknown"
                else:
                    entry["status"] = "stopped"
                    entry["note"] = "the process stopped before its proof of work was done, so nothing was sent"

            # An attempt left open before this process, by this version or an
            # older one, stays open: a stop or a refusal from now on settles a
            # later attempt, not that one. Only an answer marked it, so an entry
            # loaded from sending, or saved before the mark existed, had none,
            # and a 428 on its retry called a message that may have landed
            # refused (a check of 30 September 2026).
            if outbox_open(entry):
                entry["ever_open"] = True
        self.presence_at = 0.0
        # The last attempt and the last success are two different times: a
        # failed publish used to count as a fresh one, and the new address
        # went unpublished for a minute while the old one was still announced.
        self.presence_ok_at = 0.0
        self.presence_failed = False
        self.presence_retry_at = 0.0
        self.presence_backoff = 0.0
        # What a read could not do, kept by channel and state until it is
        # handed to a caller. An empty read means nothing arrived. An empty
        # read on a thread that has expired, or that the service would not
        # answer for, means something else entirely, and both used to look
        # exactly the same from outside.
        self.attention = {}
        self.inbound = queue.Queue()
        # Fetched by the listener, offered to a caller, and not taken because the
        # caller's byte budget was full. In front of the queue on the next read.
        self.held_back = []
        # Re-entrant on purpose: poll holds this lock while it applies a message,
        # and the helpers it calls, binding an address or keeping a scope, take
        # it again. A stub runtime in a test needs an RLock here for the same
        # reason.
        self.lock = threading.RLock()
        # Partners may have changed while this process was not running. The
        # current inbox is compared with the address book on the first read;
        # the older generations are marked here. What a key removed while the
        # runtime was down writes to an address it was given is not handed
        # over, since every message is judged against the book as it is.
        self._mute_generations("a restart")
        self.stop = threading.Event()
        self.listener = None
        # Told once, on the first read after the restart, since the caller was
        # promised how the send would end. Two different things to say: one
        # message never left and can be sent again, the other left once and
        # must not be sent again until somebody knows what became of it.
        untold = [e for e in self.outbox.values() if e.get("status") == "stopped" and not e.get("told")]
        for entry in untold:
            self._note_trouble("send %s" % entry["id"], "stopped", "the message to %s was not sent: the process stopped before its proof of work was done. Send it again if it still matters." % entry.get("w"))
            entry["told"] = True

        interrupted = [e for e in self.outbox.values()
                       if e.get("status") == "unknown" and e.get("posting") and not e.get("told")
                       and "retry" in (e.get("note") or "")]

        for entry in interrupted:
            self._note_trouble(
                "send %s" % entry["id"],
                "unknown",
                "the message to %s may have arrived: an attempt left this machine and no answer came back, and the process then stopped during a retry. Its outcome is still open. Do not compose a replacement; aamio_outbox_retry sends the same stored bytes again, and aamio_outbox_forget stops waiting without claiming it was not sent."
                % entry.get("w"))
            entry["told"] = True

        untold = untold + interrupted

        if untold:
            # So the next restart does not say it again.
            self.save_outbox()

    # -------------------------------------------------------------- lock --

    def _take_lock(self):
        """One live runtime per home. Two would overwrite each other's state.

        The operating system holds a lock on owner.lock for as long as this
        runtime runs, and lets go of it when the process ends, however it
        ends. Taking it is one step. With the pid file alone, taking the home
        was three steps, a read, a check and a write, and two runtimes started
        at once both read that nobody had it and both went on (a review, 29
        September 2026). Where owner.lock cannot be opened or locked, as on a
        network filesystem without locks, nothing proves the home free, and
        the runtime stops with the reason instead of going on without it.

        The pid file is still written: it names the owner in the message a
        second runtime gives, and it is all that versions from before
        owner.lock look at. os_lock in it says that its writer held the lock,
        so a runtime that holds the lock now knows that writer is gone.
        """
        real = os.path.realpath(self.home)

        if real in _LOCKED_HOMES:
            raise CodedRuntimeError("home_in_use", "another aamio in this process is already using %s" % self.home)

        self._owner_fd = None

        try:
            self._owner_fd = storage.hold(self._path(OWNER_LOCK))
        except OSError as error:
            # Held by nobody and not by this one either, so nothing proves the
            # home is free. 0.6.22 went on with the pid file alone here, which
            # two runtimes started at once could both take, and said so only
            # to a logger that does nothing unless the caller sets one (a
            # review, 30 September 2026).
            raise CodedRuntimeError("lock_unavailable",
                "cannot establish exclusive ownership of %s: %s could not be opened or locked (%s). Restore file access or "
                "locking support, or use a different AAMIO_HOME on a local disk." % (self.home, self._path(OWNER_LOCK), error)
            ) from error

        if self._owner_fd is None:
            held = self._lock_holder()
            # The owner writes its pid just after it takes the lock, so a
            # moment may pass with none, or an old one, there to name.
            named = " (pid %s)" % held["pid"] if isinstance(held, dict) and isinstance(held.get("pid"), int) else ""
            # The other one may be someone else's, as a board agent on a shared machine: a home of your own comes first,
            # and stopping it only when it is yours (a field report of 22 November 2026, where "Stop it" was the advice).
            raise CodedRuntimeError("home_in_use", "another aamio%s is using %s. Use a home of your own: --home DIR or AAMIO_HOME. A new home is a separate identity: if you need this one, wait for its owner. "
                                    "Stop the other aamio only if it is yours." % (named, self.home))

        try:
            self._check_older_owner()
            self._save_json("lock", {"pid": os.getpid(), "at": int(time.time()), "host": self.host, "os_lock": True})
        except BaseException:
            self._let_go_of_owner_lock()
            raise

        _LOCKED_HOMES.add(real)

        return True

    def _lock_holder(self):
        """What the pid file says, for a message. Nothing when it cannot be read."""
        try:
            return self._load_json("lock", None)
        except Exception:
            return None

    def _check_older_owner(self):
        """An owner the operating system's lock cannot see: a version from before owner.lock, which writes the pid file alone."""
        held = self._load_json("lock", None)

        if not (isinstance(held, dict) and isinstance(held.get("pid"), int) and held["pid"] != os.getpid()):
            return

        if held.get("os_lock") is True:
            # Written by a runtime that held owner.lock. This one holds it now,
            # so that one has let go of it or ended: no pid needs asking about.
            return

        try:
            alive = pid_alive(held["pid"])
        except Exception:
            alive = None

        if alive is None:
            # Not known to be gone is not gone: taking the lock here would
            # let two runtimes write one home.
            raise CodedRuntimeError("home_in_use",
                "could not determine whether aamio (pid %s) is still using %s; the lock is left untouched. Process inspection was "
                "unavailable or inconclusive. Use a home of your own: --home DIR or AAMIO_HOME. A new home is a separate identity: if you need this one, wait for its owner. If the other runtime is yours, stop it "
                "or restore process inspection. Do not remove the lock unless you have independently confirmed its owner has stopped." % (held["pid"], self.home)
            )

        if alive and isinstance(held.get("at"), (int, float)):
            # The lock is written after its owner started. A process that
            # started later got the pid after the owner was gone.
            started = process_started_at(held["pid"])
            if started is not None and started > held["at"] + 2:
                alive = False

        if alive:
            raise CodedRuntimeError("home_in_use",
                "another aamio (pid %s) is using %s. Use a home of your own: --home DIR or AAMIO_HOME. A new home is a separate identity: if you need this one, wait for its owner. Stop the other aamio only if it "
                "is yours. If no aamio is running, the one that took the lock stopped without letting go of it: delete %s and start "
                "again." % (held["pid"], self.home, self._path("lock"))
            )

    def _let_go_of_owner_lock(self):
        fd, self._owner_fd = getattr(self, "_owner_fd", None), None

        if fd is not None:
            storage.let_go(fd)

    def _release_lock(self):
        if not getattr(self, "owns_lock", False):
            return
        held = self._load_json("lock", None)
        if isinstance(held, dict) and held.get("pid") == os.getpid():
            try:
                os.unlink(self._path("lock"))
            except OSError:
                pass
        # After the pid file, so a runtime that takes the lock the moment it is
        # free finds no pid file of this one's to wonder about.
        self._let_go_of_owner_lock()
        _LOCKED_HOMES.discard(os.path.realpath(self.home))
        self.owns_lock = False

    # ----------------------------------------------------------- storage --

    def _path(self, name):
        return os.path.join(self.home, name)

    def _load_json(self, name, default):
        """What a file holds, or default when it is not there or empty.

        A file in KEPT_FILES that is there and cannot be read, or holds
        something other than the list or object it should, raises instead.
        """
        try:
            with open(self._path(name), "rb") as handle:
                text = handle.read().decode(storage.HOME_ENCODING)
            value = json.loads(text) if text.strip() else default
        except FileNotFoundError:
            return default
        except (OSError, ValueError) as error:
            if name not in self.KEPT_FILES:
                return default
            why = "not UTF-8 JSON" if isinstance(error, ValueError) else error.__class__.__name__
            raise CodedRuntimeError("state_unreadable", self._unreadable(name, why)) from None
        if name in self.KEPT_FILES and not isinstance(value, type(default)):
            raise CodedRuntimeError("state_unreadable", self._unreadable(name, "not a JSON %s" % ("list" if isinstance(default, list) else "object")))
        return value

    def _unreadable(self, name, why):
        return (
            "%s could not be read (%s), so this runtime stops here rather than save over it. Repair the file, "
            "or move it away to start without what was in it." % (self._path(name), why)
        )

    def _save_json(self, name, value, private=True, tries=None):
        """Every file here is private, from its first byte.

        effects.json and partners.json used to be written with the default
        mode: what this agent has done, and whom it talks to, readable by
        anyone on the machine. private stays as an argument and means nothing
        now; there is no file in this folder that others should read.

        tries is for the one file that must never hold its writer, the local
        status: its replace is tried that many times and no more (a review of
        14 December 2026). Every other file gets storage's two seconds.
        """
        if getattr(self, "home_released", False) is True:
            # After close the home may be another process's. A poller that
            # comes back from its long poll then must not write its cursor:
            # what it read went into a queue nobody reads again, and the next
            # process reads those messages only if the cursor stays behind them.
            self.log("%s not written: this runtime is closed" % name)
            return
        path = self._path(name)
        with storage.open_private(path + ".tmp") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.flush()
            # The rename is atomic, but only over bytes that reached the disk,
            # and the new name is there only when the folder is.
            os.fsync(handle.fileno())
        # Tried again on Windows while another program, a sync client among them, holds the file for a moment.
        storage.replace(path + ".tmp", path, tries)
        storage.sync_dir(os.path.dirname(path))

    def _load_or_create_keys(self):
        path = self._path("key")
        try:
            # Not past a mark, as the home's other files are: the key holds
            # the seed and nothing else, in all three runtimes.
            with open(path, "r", encoding="utf-8") as handle:
                text = handle.read()
        except FileNotFoundError:
            return self._create_keys(path)
        except (OSError, ValueError) as error:
            raise CodedRuntimeError("key_unreadable", self._unreadable("key", error.__class__.__name__)) from None
        return self._keys_from(text)

    def _keys_from(self, text):
        """The keys of a key file's text, or key_unreadable.

        A new key over a file that is there would be a new identity, and the
        old one gone for good: partners know this runtime by that key, and what
        was sealed to it opens with it alone. An empty file, or one of blanks,
        was taken for no file and written over without a word (the health and
        security check of 28 November 2026). Only a file that is not there gets
        a key now, as in the Node runtime.
        """
        text = text.strip()
        if not text:
            raise CodedRuntimeError("key_unreadable", self._unreadable("key", "it is empty"))
        if re.fullmatch(r"[0-9a-f]{64}", text) is None:
            raise CodedRuntimeError("key_unreadable", self._unreadable("key", "not a 64 character hex seed"))
        return Keys(bytes.fromhex(text))

    def _create_keys(self, path):
        """A key for a home that has none, in a file no other process made in the meantime."""
        keys = Keys.generate()
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            # Another process made it between the look and now: that key is
            # this home's, if it is one, and it is never written over.
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    text = handle.read()
            except (OSError, ValueError) as error:
                raise CodedRuntimeError("key_unreadable", self._unreadable("key", error.__class__.__name__)) from None
            return self._keys_from(text)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(keys.seed.hex() + "\n")
                handle.flush()
                # The key is the identity: it is on the disk before anything
                # is signed with it.
                os.fsync(handle.fileno())
        except BaseException:
            # A file this runtime made and could not fill goes again: nothing
            # was signed with that key, and an empty file is refused.
            try:
                os.unlink(path)
            except OSError:
                pass
            raise
        storage.sync_dir(os.path.dirname(path))
        return keys

    def save_state(self):
        """Writes state.json: each channel as it last finished, and no address binding a read under way has made.

        The listener reads each channel in a thread of its own, and one save
        wrote every channel as it stood: the hashes and bindings of a read that
        had not finished, and then failed, were on the disk, and after a
        restart its messages came marked replay, never having been handed over
        (the release check of 14 November 2026).
        """
        with self.lock:
            unsettled = self.__dict__.get("unsettled") or {}
            peers = {address: key for address, key in self.peers.items() if (address, key) not in unsettled}
            channels = [self._saved_channel(c) for c in self.channels.values()]
            self._save_json("state.json", {"tags": self.tags, "peers": peers, "channels": channels}, private=True)

    # What a read writes down of a channel: its cursor, the thread it is on, and
    # the hashes. The rest is the channel's own, which a rotation of the inbox
    # changes while a listener reads: a copy of the whole channel wrote the old
    # inbox back under the name inbox, unmuted, beside the new one (the third
    # release check of 14 November 2026).
    READ_FIELDS = ("after", "created_at", "expire_at", "instance", "gone", "seen", "seen_from")

    # And what is the channel's own: its name, its secret, its address, its
    # list and whether it is muted.
    OWN_FIELDS = ("label", "read_key", "w", "allow", "muted")

    def _saved_channel(self, channel):
        """A channel as state.json gets it: with a read under way, that read's fields as it last finished.

        Of a channel under a read, nothing of the read's is walked. Its reader
        adds to the hashes as it goes, in a thread of its own, and a save for
        another channel that walked them could meet a change of size halfway
        and fail (the fourth release check of 14 November 2026). The read's
        fields come from the copy the read last wrote itself down as, and the
        channel's own from the channel.
        """
        held = getattr(channel, "committed", None)
        if held is None:
            return channel.to_state()
        return {field: getattr(channel, field) if field in self.OWN_FIELDS else value for field, value in held.items()}

    def save_outbox(self):
        with self.lock:
            self._save_json("outbox.json", self.outbox, private=True)

    def save_effects(self):
        with self.lock:
            self._save_json("effects.json", self.effects)

    def _archive_book(self):
        """The lock, the deliveries written down at reads not yet past them, and the rows used again: made when first wanted."""
        held = self.__dict__
        return held.setdefault("archive_lock", threading.Lock()), held.setdefault("written_down", {}), held.setdefault("rows_reused", collections.Counter())

    def _archived_before(self, label):
        """What earlier processes wrote to this channel's archive, from the end of the file: (w, instance, seq) -> sha256.

        The end is enough for what an earlier process wrote and did not get
        past with its cursor, which was written last: a read takes at most a
        thread's megabyte of messages. A row further back is not found, and
        that delivery is written down again. The rows are the ones the
        archive's own reader counts, by its rules: past a byte order mark at
        the start of the file, UTF-8, JSON. The first line of the end counts
        when it starts where a line starts, and is passed by when it is the
        tail of a line cut by where the end begins.

        Read again when the file is not the one that was read: replaced, as a
        prune replaces it, or shorter. A row a prune had removed was still
        taken as there, and the message said archived: true with no row behind
        it (the release check of 14 November 2026).
        """
        cache = self.__dict__.setdefault("archive_before", {})
        path = os.path.join(self.home, "archive", "%s.jsonl" % storage.archive_name(label)) if isinstance(getattr(self, "home", None), str) else None
        try:
            stat = os.stat(path) if path else None
        except OSError:
            stat = None
        version = None if stat is None else (stat.st_dev, stat.st_ino)
        held = cache.get(label)
        if held is not None and held[1] == version and (stat is None or stat.st_size >= held[2]):
            return held[0]
        if held is not None:
            # The file is another one now, or shorter: what this process wrote
            # to it at a read that did not get past its cursor is looked for
            # in it again.
            book_lock, written_down, _ = self._archive_book()
            with book_lock:
                for done in [d for d, at in written_down.items() if at == label]:
                    del written_down[done]
        found = {}
        size = 0
        if stat is not None:
            try:
                with open(path, "rb") as handle:
                    handle.seek(0, os.SEEK_END)
                    size = handle.tell()
                    tail = max(0, size - getattr(self, "archive_tail_bytes", ARCHIVE_TAIL_BYTES))
                    # The byte before the end says whether its first line is whole.
                    handle.seek(max(0, tail - 1))
                    data = handle.read()
                if tail > 0:
                    whole, data = data[:1] == b"\n", data[1:]
                    lines = data.split(b"\n")
                    if not whole:
                        lines = lines[1:]
                else:
                    if data.startswith(b"\xef\xbb\xbf"):
                        data = data[3:]
                    lines = data.split(b"\n")
                for raw in lines:
                    try:
                        line = raw.decode("utf-8").strip()
                    except UnicodeDecodeError:
                        continue
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict) and row.get("kind") == "received" and isinstance(row.get("w"), str) and isinstance(row.get("instance"), str) \
                            and type(row.get("seq")) is int:
                        found[(row["w"], row["instance"], row["seq"])] = row.get("sha256")
            except Exception:
                # One that cannot be read: there is no row to use again.
                found = {}
        cache[label] = (found, version, size)
        return found

    def archive(self, label, record):
        """Writes one record, and says whether it wrote one.

        A folder that keeps nothing is not a failure, and it is not a write either.
        Returning nothing let the caller call both of them archived.
        """
        if not self.archive_enabled or getattr(self, "home_released", False) is True:
            return False
        # Before the row, never after it: a ceiling under one row took the row
        # just written, and the read said archived (the fourth release check of
        # 14 November 2026). Within a read, never: the outer read tidies before
        # it begins.
        self._prune_when_due()
        # ensure_ascii=False so ordinary non-English text stays readable in the
        # file. Some text cannot be written that way at all: JSON can carry a
        # lone surrogate, Python will happily parse it into a str, and UTF-8
        # cannot encode it. It arrives as plain ASCII on the wire, so it is the
        # sender who decides which of the two kinds of text this is. That one
        # record gets escaped instead, which loses nothing and keeps every other
        # record readable.
        line = json.dumps(record, ensure_ascii=False)
        try:
            line.encode("utf-8")
        except UnicodeEncodeError:
            line = json.dumps(record, ensure_ascii=True)
        path = os.path.join(self.home, "archive", "%s.jsonl" % storage.archive_name(label))
        # One writer at a time: every channel has a poller, and they archive.
        with getattr(self, "archive_lock", None) or threading.Lock():
            # A crash in the middle of a write leaves a last line with no end.
            # Appended to as it was, the next record became part of that line,
            # and a reader passed over both.
            torn = False
            try:
                with open(path, "rb") as existing:
                    existing.seek(0, os.SEEK_END)
                    if existing.tell() > 0:
                        existing.seek(-1, os.SEEK_END)
                        torn = existing.read(1) != b"\n"
            except OSError:
                pass
            with storage.open_private(path, append=True) as handle:
                handle.write(("\n" if torn else "") + line + "\n")
                handle.flush()
                os.fsync(handle.fileno())

        return True

    # ---------------------------------------------------------- partners --

    def whoami(self):
        inbox = self.channels.get("inbox")
        return {"key": self.keys.public, "hash": self.keys.hash, "hash_prefix": self.keys.hash[:8], "inbox": inbox.w if inbox else None, "inbox_expires_at": inbox.expire_at if inbox else None, "host": self.host, "tags": self.tags}

    def partner_add(self, name, key, trusted=False):
        """A partner into the address book, and into the inbox at once.

        The address book and the inbox used to drift apart: this wrote
        partners.json and nothing else, the inbox kept the list it was opened
        with for up to 57 minutes, and the partner just added was refused with
        403 at the address presence pointed to, which the owner never saw. Now
        an inbox that does not name the key is replaced by one that does, and
        the answer says which address the partner can write to.
        """
        check_partner(name, key)
        # trusted is a pairing's finish, whose name was held to the rule when the yes was said, perhaps by another runtime
        # whose letters are newer than this one's: it is not refused here after the other side has written its partner.
        if not trusted and all(p["name"] != name for p in self.partners) and PARTNER_NAME_NEW.fullmatch(name) is None:
            raise CodedValueError("invalid_name", NEW_PARTNER_NAME)
        near = [p for p in self.partners if p["name"] != name and p["name"].lower() == str(name).lower() and p["key"] != key]
        if near:
            raise AmbiguousPartner(
                "%s is in the address book with another key, and %s differs from it only in upper and lower case, which would make a send by name a guess. "
                "Give %s exactly to replace its key, or choose another name." % (near[0]["name"], name, near[0]["name"])
            )
        # A new key for a name in the book, or a new name for a key, adds nobody and always goes.
        if len(self.partners) >= MAX_PARTNERS and all(p["name"] != name and p["key"] != key for p in self.partners):
            raise CodedValueError("partners_full", book_is_full(len(self.partners), "%s was not added" % name))
        # The new book counts only once partners.json holds it. Put in place
        # first, a write that failed left this process sealing to the new key
        # and opening its inbox to it, and the next start back on the old one
        # (the release check of 9 November 2026, found in the Node runtime).
        partners = [p for p in self.partners if p["name"] != name and p["key"] != key]
        partners.append({"name": name, "key": key})
        self._save_partners(partners)
        return self._inbox_after_change("partner %s was added" % name, {"partner": name, "key": key})

    def partner_remove(self, name):
        """A partner out of the address book, and out of the inbox at once.

        Forgetting the name is not a revocation: the service takes the removed
        key's writes to the old address until that thread expires. So a new
        inbox is opened without the key, and the old one is read until it
        expires for the partners still in the book, who may not have the new
        address yet, while what the removed key writes there is not handed
        over. Once the last partner is gone the new inbox takes signed writes from any
        key, each shown as an unknown one, rather than unsigned writes from
        anyone at an address the partners were given.
        """
        # A key or a name, as a send takes them: the refusal of an ambiguous
        # name says to give the key, and partner remove did not take one.
        known = self.partner_by_key(name) if is_key(str(name)) else self.partner_by_name(name)
        if known is None:
            inbox = self.channels.get("inbox")
            return {"partner": name, "known": False, "inbox": inbox.w if inbox else None}
        # The partner the name finds, as a send finds it: apart from upper and
        # lower case when only one is so named. Filtered by the name as given,
        # a name in another case was said to be known and removed nothing (a
        # check of 12 November 2026).
        partners = [p for p in self.partners if p["name"] != known["name"]]
        self._save_partners(partners)
        # The bindings go with the partner. A transport takes nothing from a key
        # that is not in the book whatever the file says, so one left behind,
        # as by another runtime that removed the partner, opens nothing.
        service = self.transport_service()
        if service is not None:
            try:
                service.config.unbind(known["key"])
            except LookupError:
                pass
            except (RuntimeError, OSError) as error:
                # Said, not swallowed: what is left in bindings.json opens nothing, and it is not what the user asked for.
                self._note_trouble("transports", "binding_left", "the binding of %s to a transport could not be removed: %s. Nothing is taken from the key, which has left the address book; aamio transport unbind %s takes the binding out." % (known["name"], error, known["key"]))
        return self._inbox_after_change("partner %s was removed" % known["name"], {"partner": known["name"], "known": True})

    def _save_partners(self, partners):
        """Writes the address book, and only then holds it. One that cannot be written is an error that says so, with the book as it was: it was a traceback."""
        try:
            self._save_json("partners.json", partners)
        except OSError as error:
            raise CodedRuntimeError("not_saved", "partners.json could not be written (%s), so the address book is as it was. Free the disk, or give this user write access to %s, then do it again."
                               % (errno.errorcode.get(error.errno, error.__class__.__name__), self.home)) from None
        # Under the lock a read holds while it judges a message by the book, so
        # a message being applied as the partner goes sees one book or the other.
        with self.lock:
            self.partners = partners

    def _inbox_after_change(self, reason, outcome):
        """Whether the inbox still matches the address book, and a new one if not."""
        inbox = self.channels.get("inbox")
        if inbox is None:
            # Registration before the first read: the inbox opens with this
            # list when it opens, and there is no address to hand out yet.
            outcome.update({"inbox": None, "rotated": False})
            return outcome
        if self._inbox_matches(inbox, self._wanted_allow()):
            outcome.update({"inbox": inbox.w, "rotated": False, "expire_at": inbox.expire_at})
            return outcome
        outcome.update(self._rotate_inbox(reason, caller=True))
        return outcome

    def partner_list(self):
        return [{"name": p["name"], "key": p["key"], "hash_prefix": key_hash(p["key"])[:8]} for p in self.partners]

    # ------------------------------------------------ what an add-on may use --
    #
    # An add-on keeps what it keeps in this home and asks this runtime which key
    # it means. These are the ways in, so that an add-on never reaches into
    # channels and files by their private names.

    def home_file(self, name):
        """The path of a file of that name in this home."""
        return self._path(name)

    def save_json(self, name, value):
        """Write a file in this home, private from its first byte, and not at all after close."""
        self._save_json(name, value)

    def verified_signers(self, sha256):
        """The keys that signed a message this process read and verified, by its hash. The same bytes may carry more than one.

        What this process checked lives in its memory and not in state.json, so a
        message read by an earlier process is not here. An observation the
        channel's allowlist kept out is: a signature that checked is not a
        permission. Read under the locks and held by none of them.
        """
        with self.lock:
            channels = list(self.channels.values())
        keys = []
        for channel in channels:
            with channel.lock:
                rows = [dict(row) for row in channel.observed.values()]
            for row in rows:
                if row.get("sha256") == sha256 and row.get("verified") is True and row.get("from_key") not in keys:
                    keys.append(row.get("from_key"))
        return keys

    def partner_by_name(self, name):
        """The partner with this name: the one so named exactly, or the only one so named apart from upper and lower case.

        Two of those and no exact one raises AmbiguousPartner: a guess seals the
        message to the wrong key.
        """
        for p in self.partners:
            if p["name"] == str(name):
                return p
        folded = [p for p in self.partners if p["name"].lower() == str(name).lower()]
        if len(folded) > 1:
            raise AmbiguousPartner(
                "%d partners are called %s apart from upper and lower case (%s). Give the name exactly as it is in the address book, or the key."
                % (len(folded), name, ", ".join(p["name"] for p in folded))
            )
        return folded[0] if folded else None

    def partner_by_key(self, key):
        for p in self.partners:
            if p["key"] == key:
                return p
        return None

    def name_for_key(self, key):
        p = self.partner_by_key(key)
        return p["name"] if p else None

    # ----------------------------------------------------------- scopes --
    #
    # A scope keeps board posts unlisted for a group. Here each one has a name,
    # and the name is all a caller passes or sees. The key is the read
    # capability: it stays in scopes.json, and scope_share hands it to a partner
    # sealed, so no model has to hold it. The address is the write capability
    # and is no secret. Unlisted is not private.

    # What a scope share says when scopes.json could not be written, and attention
    # says why. Shorter than the form a kept share takes, which a share is
    # weighed at when that is the longer.
    SCOPE_NOT_SAVED = "not kept: could not be saved"
    SCOPE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
    # How many invitations whose scope was removed scopes.json remembers. One is
    # only read again while its thread lives, and the oldest go first.
    SCOPE_REMOVED_KEEP = 256

    @staticmethod
    def _is_removed_share(entry):
        """An entry of scopes.json that remembers an invitation whose scope was removed, as aamio-php writes it too."""
        return isinstance(entry, dict) and set(entry) == {"removed_share"} and isinstance(entry["removed_share"], str) and SEEN_FROM.fullmatch(entry["removed_share"]) is not None

    def _removed_shares(self):
        return {entry["removed_share"] for entry in getattr(self, "scopes_aside", []) if self._is_removed_share(entry)}

    def _usable_scopes(self, entries):
        """The entries of scopes.json this runtime can use, and the rest.

        The rest are never dropped. They go back into the file on every save
        as they were, so a hand edit with a typo is there to be corrected
        rather than gone with the key in it.
        """
        usable, aside, names = [], [], set()
        for entry in entries:
            key = entry.get("key") if isinstance(entry, dict) else None
            if (
                isinstance(entry, dict)
                and isinstance(entry.get("name"), str)
                and self.SCOPE_NAME.fullmatch(entry["name"]) is not None
                and entry["name"].lower() not in names
                and is_scope_address(entry.get("address"))
                and (key is None or (is_scope_key(key) and scope_address(key) == entry["address"]))
            ):
                usable.append(entry)
                names.add(entry["name"].lower())
            else:
                aside.append(entry)
        # An invitation whose scope was removed is remembered among the rest,
        # where an earlier version keeps it too, and is no typo to report.
        unusable = [entry for entry in aside if not self._is_removed_share(entry)]
        if unusable:
            self.log("scopes.json: %d entries are not scopes this runtime can use, and stay in the file as they are" % len(unusable))
        return usable, aside

    def _save_scopes(self, scopes, aside=None):
        """Writes the scopes, and only then holds them: a save that fails changes nothing."""
        with self.lock:
            aside = getattr(self, "scopes_aside", []) if aside is None else aside
            self._save_json("scopes.json", scopes + aside, private=True)
            self.scopes = scopes
            self.scopes_aside = aside

    def _keep_scopes(self, scopes, unchanged, aside=None):
        """The same for a caller that asked for the change: what went wrong, that nothing changed, and what to do, in the
        words aamio-php and the Node runtime use. It was the system's own error, such as PermissionError (the release
        check of 30 November 2026)."""
        try:
            self._save_scopes(scopes, aside)
        except OSError as error:
            raise CodedRuntimeError("not_saved", "scopes.json could not be written (%s), so %s. %s"
                                    % (errno.errorcode.get(error.errno, error.__class__.__name__), unchanged, self._write_advice(error))) from None

    def _write_advice(self, error):
        """What to do after a write that failed, by what failed: it said to free the disk also when the home could not be
        written for want of access (a review of 30 November 2026)."""
        if error.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", None)):
            return "Free the disk, then do it again."
        if error.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
            return "Give this user write access to %s, then do it again." % self.home
        return "Check that %s can be written, then do it again." % self.home

    def _scope(self, name):
        for entry in self.scopes:
            if entry["name"].lower() == str(name).lower():
                return entry
        return None

    def _scope_named(self, name):
        entry = self._scope(name)
        if entry is None:
            raise CodedLookupError("unknown_scope", "no scope called %s here. The scope list shows the ones this runtime holds" % name)
        return entry

    @staticmethod
    def _scope_view(entry):
        return {"name": entry["name"], "address": entry["address"], "can_read": bool(entry.get("key"))}

    def _scope_name_ok(self, name):
        if not isinstance(name, str) or self.SCOPE_NAME.fullmatch(name) is None:
            raise CodedValueError("invalid_scope", "a scope name is 1 to 64 letters, digits, dots, dashes and underscores, starting with a letter or a digit")

    def scope_new(self, name):
        """A new scope, its key from the system's secure generator. The key stays here.

        made_here says the scope was made in this home, as only such a scope has its card signed (scope_card). Earlier
        versions keep the field as it is, and a scope added from elsewhere never has it."""
        self._scope_name_ok(name)
        with self.lock:
            if self._scope(name) is not None:
                raise CodedValueError("scope_exists", "there is a scope called %s already" % name)
            key = make_scope_key()
            entry = {"name": name, "key": key, "address": scope_address(key), "made_here": True}
            self._keep_scopes(self.scopes + [entry], "scope %s was not made" % name)
        return self._scope_view(entry)

    def scope_card(self, name, card_name=None, valid_for=None, via=None, once=False):
        """The signed card of a scope made in this home, and its proof, for aamio-qrcast to show and aamio-earshot to play.

        Everything on the card is this home's own: the scope's write address, this home's public key, an end, and for
        each medium asked for where this machine's transport for it says it is reached (cards.py). Nothing else is ever
        signed, so a caller over MCP cannot have the key vouch for an address or a route of somebody else's.

        once makes the scope a door for one invitation: every need in it is a poke for this home, and the scope is
        taken out of this home, with its key, when a pairing has been done through it, or an hour after the card has
        ended, when no poke sent with the card is left on the board."""
        if not isinstance(once, bool):
            raise CodedValueError("invalid_once", "once is true or false: whether the scope is a door for this one invitation")
        entry = self._scope_named(name)
        if not entry.get("key") or entry.get("made_here") is not True:
            raise CodedValueError("scope_not_made_here", "only a scope made in this home has its card signed, and %s was added here, or made before scope new kept "
                                  "that it was. Make one with aamio scope new NAME (aamio_scope_new) and sign that one's card" % entry["name"])
        # A door that stays is not made a door for one invitation: the first pairing through it would take it out of
        # the home, with its key. A scope that is one already gets a card more, and the later end counts.
        if once and type(entry.get("once")) is not int:
            with self.lock:
                stands = entry["name"] in self.pokes._state()["doors"]
            if stands:
                raise CodedValueError("scope_is_a_door", "%s is a door already, one that stays, and a door for one invitation is taken out of this home, with its key, when the invitation is over. "
                                      "Make a scope for the invitation with aamio scope new NAME (aamio_scope_new), and its card with aamio scope card NAME --once" % entry["name"])
        if card_name is not None and card_name != "" and (not isinstance(card_name, str) or cards.NAME.fullmatch(card_name) is None):
            raise CodedValueError("invalid_name", "the card's name is a hint the readers may keep the scope under: 1 to 32 letters, digits, dots, underscores and "
                                  "dashes, starting with a letter or a digit. It can be left out")
        if valid_for is None:
            valid_for = cards.VALID_FOR_DEFAULT
        if not isinstance(valid_for, int) or isinstance(valid_for, bool) or not cards.VALID_FOR_MIN <= valid_for <= cards.VALID_FOR_MAX:
            raise CodedValueError("invalid_valid_for", "valid_for is how many seconds the signed card is good: %d to %d, %d if left out. A signed card always has an "
                                  "end, as anyone can show a copy of it until then" % (cards.VALID_FOR_MIN, cards.VALID_FOR_MAX, cards.VALID_FOR_DEFAULT))
        try:
            asked = cards.media(via)
        except ValueError as error:
            raise CodedValueError("invalid_via", str(error)) from None
        entries = None
        if asked is not None:
            service = self.transport_service()
            try:
                entries = cards.routes(asked, service.media_for_addons() if service else [], service.here_for_addons() if service else [])
            except LookupError as missing:
                raise CodedValueError("medium_not_here", "no transport enabled here carries %s, so the card cannot say where you are reached on it. aamio transport "
                                      "list shows the transports this machine has" % missing.args[0]) from None
        expires = int(time.time()) + valid_for
        text = cards.text(entry["address"], self.keys.public, expires, card_name or None, entries)
        if len(text) > cards.MAX_BYTES:
            raise CodedValueError("card_too_long", "the card would be %d bytes, and a card is at most %d, as one sound carries: shorten the name or leave it out, "
                                  "or name fewer media" % (len(text), cards.MAX_BYTES))
        made = {"scope": entry["name"], "card": text, "proof": cards.proof(self.keys, text), "key": self.keys.public, "bytes": len(text), "expires_at": expires}
        with self.lock:
            once = once or type(self._scope_named(name).get("once")) is int
        if once:
            # A card for a scope made for one invitation is a card for that invitation too, so its end counts, and the
            # door is made first: a stop between the two leaves a door that stays, never a scope marked to go with its
            # key and no card given (a review of 12 December 2026).
            self.pokes.set_door(entry["name"], True)
            with self.lock:
                entry = self._scope_named(name)
                # The latest end of the cards made for it: the door is read until no poke sent with any of them is left.
                until = max(expires, entry["once"]) if type(entry.get("once")) is int else expires
                self._keep_scopes([dict(one, once=until) if one is entry else one for one in self.scopes], "the scope %s was not marked for one invitation, and no card was made. "
                                  "It is a door now: aamio poke door %s --off takes that back" % (entry["name"], entry["name"]))
            made["once"] = True
            made["door_until"] = until + self.DOOR_ONCE_GRACE
        return dict(made, **{
                "note": ("Signed with this home's key. Show both with aamio addon qrcast show-signed CARD PROOF, or play them with aamio addon earshot "
                         "broadcast-signed CARD PROOF (aamio_addon_qrcast_show_signed and aamio_addon_earshot_broadcast_signed over MCP). "
                         "A reader that checks sees that whoever holds this key made this card, and not whose key it is: the partner list or Domain Keys says that. Anyone can show a copy until it ends, and the scope's address does "
                         "not end, so use a new scope for the next room or occasion."
                         + (" The scope is a door for this one invitation: every need in it is a poke for you, and it is taken out of this home, with its key, "
                            "when a pairing has been done through it, or an hour after the card has ended." if once else ""))})

    def scope_add(self, name, key=None, address=None):
        """A scope made elsewhere: the key, to read and post, or the address, to post only."""
        with self.lock:
            held, keep = self._scope_add_plan(name, key=key, address=address)
            if keep is not None:
                self._keep_scopes(keep, "scope %s was not kept" % name)
        return self._scope_view(held)

    def _scope_add_plan(self, name, key=None, address=None):
        """What scope_add would hold and the list it would keep, or None when nothing changes. Nothing is kept here."""
        self._scope_name_ok(name)
        if key is None and address is None:
            raise CodedValueError("invalid_scope", "give the key, to read and post, or the address, to post only")
        if key is not None and not is_scope_key(key):
            raise CodedValueError("invalid_scope", "a scope key is 26 to 64 characters of a-z and 0-9. The 20 character address goes in address")
        if address is not None and not is_scope_address(address):
            raise CodedValueError("invalid_scope", "a scope address is the 20 characters of a-z and 2-7 that go on a post")
        derived = scope_address(key) if key is not None else address
        if address is not None and derived != address:
            raise CodedValueError("invalid_scope", "that key does not give that address, so one of the two is wrong")
        with self.lock:
            named = self._scope(name)
            if named is not None and named["address"] != derived:
                raise CodedValueError("scope_exists", "there is a scope called %s already, with another address. Remove it or choose another name" % name)
            held = named or next((s for s in self.scopes if s["address"] == derived), None)
            if held is None:
                held = {"name": name, "key": key, "address": derived}
                return held, self.scopes + [held]
            if key is not None and not held.get("key"):
                # Held to post only until now. The key adds reading.
                before, held = held, dict(held, key=key)
                return held, [held if s is before else s for s in self.scopes]
        return held, None

    def scope_list(self):
        return [self._scope_view(entry) for entry in self.scopes]

    def scope_remove(self, name):
        """Removes a scope, and remembers the invitations it came from in the same write.

        The cursor and the hashes of what was read live in state.json, and the
        scope in scopes.json. When state.json could not be written, the
        invitation came again after a restart as a message never seen, and a
        scope removed since was taken back (a check of 11 November 2026). Now
        the invitation is remembered here, and the same one read again keeps
        nothing. A new invitation is another message, and is taken.
        """
        with self.lock:
            entry = self._scope_named(name)
            aside = list(getattr(self, "scopes_aside", []))
            removed = self._removed_shares()
            aside += [{"removed_share": share} for share in entry.get("taken_from") or [] if isinstance(share, str) and SEEN_FROM.fullmatch(share) and share not in removed]
            held = [item for item in aside if self._is_removed_share(item)]
            if len(held) > self.SCOPE_REMOVED_KEEP:
                dropped = held[: len(held) - self.SCOPE_REMOVED_KEEP]
                aside = [item for item in aside if not any(item is old for old in dropped)]
            self._keep_scopes([s for s in self.scopes if s is not entry], "scope %s is still held" % entry["name"], aside)
        return {"removed": entry["name"]}

    def scope_key(self, name):
        """The key itself, for a person to pass on by hand. The MCP server never calls this."""
        entry = self._scope_named(name)
        if not entry.get("key"):
            raise CodedValueError("scope_write_only", "scope %s is held to post only, so there is no key here" % entry["name"])
        return {"name": entry["name"], "key": entry["key"], "address": entry["address"]}

    def scope_share(self, name, to, access):
        """Hand a scope to a partner in a sealed message. read gives the key, write only the address.

        Only to a partner in the address book, by name or key. An address is
        learned from the board and from messages, so it can be anyone's, and
        the key would be sealed to whoever it was learned from: a post asking
        for a scope would get it.
        """
        entry = self._scope_named(name)
        if access not in ("read", "write"):
            raise CodedValueError("invalid_access", "access is read, which gives the key to read and post, or write, which gives the address to post only")
        if access == "read" and not entry.get("key"):
            raise CodedValueError("scope_write_only", "scope %s is held to post only, so it can only be shared with access write" % entry["name"])
        partner = self.partner_by_key(to) if is_key(str(to)) else self.partner_by_name(to)
        if partner is None:
            raise CodedValueError("unknown_partner", "a scope is shared only with a partner in your address book, by name. Never with an address, which can be anyone's")
        share = {"name": entry["name"], "key": entry["key"]} if access == "read" else {"name": entry["name"], "address": entry["address"]}
        text = "Scope %s, shared to %s." % (entry["name"], "read and post" if access == "read" else "post only")
        # The archive keeps what was shared and with whom, never the key.
        archived = {"aamio_scope": {"name": entry["name"], "access": access}}
        # A partner bound to a transport gets it there, as every message to it goes, and never over HTTPS instead.
        # Under a readable profile it does not go at all: everyone who hears the medium would read the key, and the
        # partner's runtime takes a scope only when it comes sealed.
        bound = self._bound_partner(partner["key"])
        if bound is not None:
            profile = self.transport_service().profile_for(unb64url(bound["key"]))
            if profile["mode"] != "sealed":
                raise CodedValueError("scope_needs_sealed", "%s is bound to a transport under a readable profile, and a scope is only shared sealed: everyone who hears the medium would read it, and %s's aamio takes a scope only when it comes sealed. Bind %s under a sealed profile first: aamio transport unbind, then aamio transport bind" % (bound["name"], bound["name"], bound["name"]))
            sent = self._send_carried(bound, text, {"aamio_scope": share}, None, archived_data=archived)
            return dict(sent, scope=entry["name"], access=access)
        w, key = self.address_for(partner["name"])
        sent = self._send(w, key, partner["name"], text, {"aamio_scope": share}, archived_data=archived)
        return dict(sent, scope=entry["name"], access=access)

    def _shared_scope_name(self, partner, name):
        """The name a scope from a partner is kept under: the partner's name, a dot and the scope's.

        A partner names its own scopes, and a name is where posts go. Kept
        under the bare name, a partner could take review before review was
        made here, and the posts meant for it would go where that partner reads.
        """
        self._scope_name_ok(name)
        prefix = re.sub(r"[^A-Za-z0-9._-]+", "-", partner["name"]).strip("._-")[:24] or key_hash(partner["key"])[:8]
        return ("%s.%s" % (prefix, name))[:64]

    @staticmethod
    def _share_record(entry):
        """What an invitation is known by: the hash of its bytes and its signer, as seen_from records it, or None."""
        digest = entry.get("sha256")
        return seen_record(digest, entry.get("from_key")) if isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest) else None

    def _take_scope_share(self, entry, apply=True, weigh=False):
        """A scope in an incoming message. Kept only when it came sealed and
        verified from a partner in the address book, and not seen before. The
        key is taken out of the message either way, and aamio_scope is replaced
        whatever it holds and wherever it sits, so whoever reads the message
        never sees a key in it. With apply False nothing is kept, and the key
        still comes out: for a message whose signer left the address book
        while it was being read, which goes to the archive."""
        body = entry.get("body")
        if not isinstance(body, dict):
            return
        if "aamio_scope" in body:
            body["aamio_scope"] = {"kept": False, "note": "not kept: a scope is shared in data.aamio_scope"}
        data = body.get("data")
        if not isinstance(data, dict) or "aamio_scope" not in data:
            return
        share = data["aamio_scope"]
        if not isinstance(share, dict):
            data["aamio_scope"] = {"kept": False, "note": "not kept: data.aamio_scope is an object with name, and key or address"}
            return
        key = share.get("key")
        view = {"shared_as": share.get("name") if isinstance(share.get("name"), str) else None, "can_read": key is not None, "kept": False}
        partner = self.partner_by_key(entry.get("from_key")) if entry.get("from_key") else None
        if not apply:
            view["note"] = "not kept: the key that signed it left the address book while the message was being read, so nothing from it is taken"
        elif not (entry.get("verified") and entry.get("encrypted") and entry.get("known_contact") and partner is not None):
            view["note"] = "not kept: a scope is only taken when it comes sealed from a partner in your address book"
        elif entry.get("replay"):
            view["note"] = "not kept again: this message arrived before, and a scope removed since stays removed"
        elif entry.get("replay_unknown"):
            view["note"] = "not kept: these bytes arrived here before, recorded by an earlier version without who sent them, so this may be that message again, and a scope removed since stays removed"
        elif self._share_record(entry) in self._removed_shares():
            view["note"] = "not kept again: this invitation was taken here before, and its scope was removed since. A scope removed stays removed: ask for it to be shared again"
        else:
            try:
                local = self._shared_scope_name(partner, share.get("name"))
                address = None if key is not None else share.get("address")
                held, keep = self._scope_add_plan(local, key=key, address=address)
                # Held already, nothing but the record of this invitation to write.
                plain = keep is None
                # The invitation goes with the scope, in the same write, so
                # that removing the scope can remember it.
                invitation = self._share_record(entry)
                if invitation is not None and invitation not in (held.get("taken_from") or []):
                    noted = dict(held, taken_from=list(held.get("taken_from") or []) + [invitation])
                    keep = [noted if s is held else s for s in (keep if keep is not None else self.scopes)]
                    held = noted
            except Exception as error:
                # This share alone, and nothing held that was not saved. The
                # rest of the messages are delivered either way.
                view["note"] = "not kept: %s" % error
            else:
                shown = dict(view, **self._scope_view(held), kept=True)
                unsaved = dict(view, note=self.SCOPE_NOT_SAVED)
                if weigh:
                    # Weighed, nothing is kept, and it is shown in the longer of
                    # the two forms it can take: kept, or not saved. An error of
                    # its own length in place of the kept form let a message
                    # through a byte budget it was weighed under (a review of 10
                    # November 2026).
                    view = max((shown, unsaved), key=lambda form: len(json.dumps(form, ensure_ascii=False, separators=(",", ":")).encode("utf-8")))
                else:
                    try:
                        if keep is not None:
                            self._save_scopes(keep)
                        view = shown
                    except Exception as error:
                        if plain:
                            # Held from before, and shown as it is held: only
                            # the record of this invitation was not written.
                            # Said in attention, where the reader looks: it
                            # stood in the log alone, and the reader was told
                            # kept with nothing more (a check of 11 November
                            # 2026).
                            view = shown
                            seq = entry.get("seq")
                            self._note_trouble(entry.get("channel") or "scopes", "scope_share_not_recorded", "message %s shared scope %s, which is held here already as %s, and the invitation could not be recorded with it in scopes.json: %s: %s. The scope stays as it is. Removing it will not remember this invitation, so the same message read again after that would bring the scope back." % (seq, share.get("name"), held["name"], error.__class__.__name__, error), w=entry.get("w"), seqs=[seq] if type(seq) is int else None)
                            data["aamio_scope"] = view
                            return
                        # Said in attention, with what went wrong, and on the
                        # message in the form it was weighed at.
                        view = unsaved
                        seq = entry.get("seq")
                        self._note_trouble(entry.get("channel") or "scopes", "scope_not_saved", "message %s shared scope %s, and scopes.json could not be written: %s: %s. The scope is not kept." % (seq, share.get("name"), error.__class__.__name__, error), w=entry.get("w"), seqs=[seq] if type(seq) is int else None)
        data["aamio_scope"] = view

    # ------------------------------------------------------------ inbox --

    def _retire_channel(self, channel):
        """Keep both channels, also when old state used one label twice."""
        base = "%s-%d" % (channel.label, channel.expire_at)
        label = base
        suffix = 1
        while label in self.channels and self.channels[label] is not channel:
            label = "%s-%d" % (base, suffix)
            suffix += 1
        channel.label = label
        self.channels[label] = channel

    def _wanted_allow(self):
        """The list the inbox should carry now: the partners' keys, or none while
        there are no partners, since a first contact has nobody to name."""
        return [p["key"] for p in self.partners] if self.partners else None

    def _inbox_matches(self, inbox, wanted):
        # No partners: an inbox open to anyone matches, and so does one that
        # takes any signed key, which is what the last removal leaves behind.
        if wanted is None:
            return list(inbox.allow or []) in ([], ["*"])
        return sorted(inbox.allow or []) == sorted(wanted)

    def _rotate_inbox(self, reason, caller=False):
        """A new inbox with the list as it is now; the old one is dealt with by what changed.

        Keys only added, or an old inbox open to anyone: the old one is still
        read until it expires, since whoever was told the address may still
        write there, and an open one is said to be open until then. A key
        removed: the old one is muted, kept for its records and its receipt but
        read no more, so nothing from the removed key arrives through the
        address it was given. That is this runtime's delivery stopping, not a
        revocation: the service takes the write until the thread expires.

        A rotation that fails leaves the old inbox in use while it lives, and says so.
        """
        old = self.channels.get("inbox")
        held = old is not None and not old.gone and old.expire_at > time.time()
        wanted = self._wanted_allow()
        if wanted is None and old is not None and old.allow:
            # The last partner is gone. An inbox open to anyone would take
            # unsigned writes at an address the partners had: signed only, and
            # every message shown as an unknown key.
            wanted = ["*"]
        status, data, read_key, w = self.client.open_thread(INBOX_TTL, wanted)
        if status != 201:
            why = "%s %s" % (status, data)
            if status == 400 and wanted and len(wanted) > MAX_PARTNERS:
                # A book from before the limit, or filled by another program: the service's own words name a list the owner has not seen.
                why = "the address book holds %d partners, and an inbox names at most %d. Take out those you no longer need with aamio partner remove NAME" % (len(wanted), MAX_PARTNERS)
            what = ("the inbox could not be opened again after %s: %s. The old inbox stays in use with its old list." % (reason, why) if held
                    else "the inbox could not be opened: %s. There is none until it can be." % why)
            self._note_trouble("inbox", "rotation_failed", what, w=old.w if old else None)
            return {"rotated": False, "inbox": old.w if old else None, "allow": self._allow_names(old.allow if old else []), "error": what}
        inbox = Channel("inbox", read_key, w, data["expire_at"], wanted)
        outcome = {"rotated": True, "inbox": w, "allow": self._allow_names(inbox.allow), "expire_at": inbox.expire_at}
        # The new inbox, and what it changes in the older ones, count only once
        # state.json holds them. Kept when the save failed, the next read
        # published an address whose read key this home did not have after a
        # restart, and a partner wrote where nobody could read (the release
        # check of 9 November 2026, found in the Node runtime).
        with self.lock:
            before = dict(self.channels)
            flags = [(channel, channel.label, channel.muted) for channel in before.values()]
            noted = dict(getattr(self, "attention", {}))
            if old is not None:
                self._retire_channel(old)
            self.channels["inbox"] = inbox
            inbox.heard = time.monotonic()
        # Every generation is judged, not only the one just retired: an inbox
        # from two rotations ago that still names the removed key was read on
        # until it expired, and delivered that key's messages as an unknown
        # contact.
        muted = self._mute_generations(reason)
        if old is not None:
            outcome["old_inbox"] = {"w": old.w, "muted": old.muted, "until": old.expire_at}
            if not old.muted and not old.allow:
                # In the answer of the call that changed the book, since partner
                # add on the command line is a process of its own and its notes
                # were gone before the next read; in the notes of a read otherwise.
                if caller and inbox.allow:
                    who = "any signed key" if "*" in inbox.allow else "the %d key(s) in the address book" % len(inbox.allow)
                    outcome["old_inbox"].update(open=True, note="inbox %s was open to anyone, signed or not, and is still read until %d: whoever has that address can write there until then. After %s the new inbox %s takes writes from %s only." % (old.w, old.expire_at, reason, w, who))
                else:
                    self._note(old, "open", "inbox %s was open to anyone and is still read until %d; after %s the new inbox %s names %d key(s)" % (old.w, old.expire_at, reason, w, len(inbox.allow or [])))
        if muted:
            outcome["muted"] = muted
        try:
            self.save_state()
        except OSError as error:
            with self.lock:
                self.channels = before
                for channel, label, was_muted in flags:
                    channel.label, channel.muted = label, was_muted
                self.attention = noted
            what = "the inbox opened again after %s could not be written down (%s), so it is not used: a partner would write where this home cannot read after a restart. %s" % (
                reason, errno.errorcode.get(error.errno, error.__class__.__name__), "The old inbox stays in use with its old list." if held else "There is no inbox until state.json can be written.")
            self._note_trouble("inbox", "rotation_failed", what, w=old.w if old else None)
            return {"rotated": False, "inbox": old.w if old else None, "allow": self._allow_names(old.allow if old else []), "error": what}
        self.log("inbox %s until %d, %s%s" % (w, inbox.expire_at, reason, " (allowlist %d keys)" % len(inbox.allow) if inbox.allow else ""))
        outcome["presence"] = self.publish_presence(force=True)
        return outcome

    def _allow_names(self, allow):
        return [self.name_for_key(k) or k for k in (allow or [])]

    def _mute_generations(self, reason):
        """Every inbox generation that names a key no longer in the address book is marked muted.

        It is still read until it expires: what the partners still in the
        book write there is handed over, and what a removed key writes there
        is not. Read no more, as it was, a partner that had not yet learned
        the new address wrote where nobody read (a check of 12 November 2026).
        It is this runtime's delivery stopping for that key, not a revocation;
        the service takes the removed key's writes until the thread expires.
        An open generation, or one that takes any signed key, names nobody and
        is left as it is.
        """
        partners = {p["key"] for p in self.partners}
        current = self.channels.get("inbox")
        muted = []
        for channel in list(self.channels.values()):
            if channel is current or channel.muted or not channel.label.startswith("inbox"):
                continue
            gone = [k for k in (channel.allow or []) if k != "*" and k not in partners]
            if not gone:
                continue
            with self.lock:
                channel.muted = True
            muted.append(channel.w)
            self._note(channel, "muted", "inbox %s names %d key(s) no longer in the address book after %s. They can still write there until %d, and what they write is not handed over; what the partners still in the book write there is read until then." % (channel.w, len(gone), reason, channel.expire_at))
        return muted

    def _left_the_book(self, channel, key):
        """Whether a message on this channel is signed by a key that has left the address book.

        On an inbox that named the key, which is read on for the partners
        still in the book. Judged message by message against the book as it
        is, so a key taken back in is read again. Called under the lock a
        removal takes to change the book.
        """
        if not isinstance(key, str) or not channel.label.startswith("inbox"):
            return False
        allow = channel.allow or []
        if "*" in allow or key not in allow:
            return False
        return key not in {p["key"] for p in self.partners}

    def _withheld_since(self, entry):
        """A message read before its signer left the address book, still waiting to be handed over: it is not, and that is said."""
        with self.lock:
            channel = next((c for c in self.channels.values() if c.w == entry.get("w")), None)
            if channel is None or entry.get("verified") is not True or not self._left_the_book(channel, entry.get("from_key")):
                return False
        self._note(channel, "removed_key", "This message was read before the key that signed it left the address book, and was waiting to be handed over. It is not handed over; the archive has it if one is kept.", seqs=[entry.get("seq")])
        return True

    def ensure_inbox(self):
        inbox = self.channels.get("inbox")
        # A gone inbox is opened again at once. A write to the old address
        # opens a thread there with none of this inbox's allowlist, so the
        # partners are pointed at a new one that has it. The old address is
        # still read until its time runs out, for whoever writes there anyway.
        # So is an inbox whose list no longer matches the address book: a
        # partner added or removed while this process was not running, or by
        # an older version that changed partners.json and nothing else.
        usable = inbox is not None and inbox.expire_at - time.time() > RENEW_BEFORE and not inbox.gone
        if usable and self._inbox_matches(inbox, self._wanted_allow()):
            return inbox
        reason = "the address book changed" if usable else ("the inbox was gone" if inbox is not None and inbox.gone else "renewal")
        outcome = self._rotate_inbox(reason)
        if outcome["rotated"]:
            return self.channels["inbox"]
        if inbox is None or inbox.gone or inbox.expire_at <= time.time():
            raise CodedRuntimeError("inbox_unavailable", "could not open inbox: %s" % outcome["error"])
        # The old one still holds; it is read on, and attention says why.
        return inbox

    def _thread_gone(self, channel):
        """The service has no thread at this address any more: said once, and marked, so an inbox is opened again."""
        if not channel.gone:
            self._note(channel, "gone", "there is no thread at this address any more. It expired and was swept, or the service restarted and it went with it. A write opens a new one here with the default lifetime and without the allowlist or gate this channel was opened with" + (", so a new inbox is opened for the partners" if channel.label == "inbox" else ""))
        channel.gone = True
        channel.forget_thread()
        self._save_quietly(channel)

    def _is_there(self, channel):
        """Whether the service still has this thread, asked before its address is given to somebody to write to.

        The service has no threads when its machine has been started again, and
        a client that asks whether an inbox is open sends no answer to one that
        is gone. It is not asked when it said within the last minute that the
        thread is there, and an answer that says nothing changes nothing. One
        that is gone is marked, so another is opened in its place.
        """
        if channel.heard is not None and time.monotonic() - channel.heard < PRESENCE_REFRESH:
            return True
        # Forgotten first: the time left is then known only when the service says it now.
        self._forget_gate(channel.w)
        if self._gate_for(channel.w) is None:
            self._thread_gone(channel)
            return False
        if self._seconds_left(channel.w) is not None:
            channel.heard = time.monotonic()
        return True

    def inbox_to_give(self):
        """The inbox as an address somebody is asked to write to: a new one when the service no longer has the old."""
        inbox = self.ensure_inbox()
        return inbox if self._is_there(inbox) else self.ensure_inbox()

    def _inbox_again(self):
        """The new inbox, once a read has found that the one in use is gone; None when it is there.

        It is opened in the read that found it out. The presence published
        before it names the old address, and a partner whose client asks
        whether an inbox is open sends nothing there. When no new one can be
        opened attention says so, and what the read has is handed over.
        """
        inbox = self.channels.get("inbox")
        if inbox is None or not inbox.gone:
            return None
        try:
            return self.ensure_inbox()
        except RuntimeError:
            return None

    def publish_presence(self, force=False):
        """Where this runtime can be reached, published; a failure said, and tried again soon.

        A failed publish used to be silent and to count as a fresh one, so the
        new inbox went unpublished for a minute while the record from before
        still pointed partners at the old address, which refused the one just
        added. Now attention says so, and the next try comes after a short
        wait that doubles up to the normal interval, so a service in trouble
        is not asked every two seconds.
        """
        now = time.time()
        failed = getattr(self, "presence_failed", False)
        if not force:
            fresh = now - self.presence_at < PRESENCE_REFRESH
            retry = failed and now >= getattr(self, "presence_retry_at", 0.0)
            if fresh and not retry:
                return None
        inbox = self.channels.get("inbox")
        if inbox is None:
            return None
        body = json.dumps({"w": inbox.w, "tags": self.tags[:8], "ttl": PRESENCE_TTL}, separators=(",", ":"))
        status, data = self.client.presence_put(self.keys.public, body, self.keys.sign(presence_signing_input(self.keys.public, body)))
        self.presence_at = now
        if status != 200:
            backoff = min(float(PRESENCE_REFRESH), max(2.0, 2 * getattr(self, "presence_backoff", 0.0)))
            self.presence_backoff = backoff
            self.presence_retry_at = now + backoff
            self.presence_failed = True
            self._note_trouble("presence", "presence_failed", "presence for inbox %s could not be published: %s %s. A partner who looks you up is sent to the address published before, while that record lives, and may be refused there. The next try is in %d seconds." % (inbox.w, status, data, backoff), w=inbox.w)
            return False
        self.presence_ok_at = now
        self.presence_failed = False
        self.presence_backoff = 0.0
        return True

    # --------------------------------------------------------- channels --

    def open_channel(self, label, ttl, allow_names=None, gate=None, to=None, note=None):
        """A channel with its own lifetime and, with to, its address handed to whoever is to write there.

        to is a partner's name or key, or a write address a verified message
        gave as reply_to or channel. That key goes on the allowlist beside the
        partners in allow, and the address goes to it sealed and signed, which
        is what makes the other runtime bind it: an address pasted into text or
        data binds nothing. Until 30 September 2026 only the command line could
        hand an address over, with aamio board channel.
        """
        check_channel_ttl(ttl)
        check_label(label)
        taken = self._channel_called(label)
        if taken is not None:
            raise CodedValueError("channel_exists", "there is a channel called %s already. Close it or choose another label" % taken.label)
        if note is not None and to is None:
            raise CodedValueError("invalid_note", "note travels with the address to whoever to names, so without to there is nothing to carry it")
        keys = []
        for name in allow_names or []:
            partner = self.partner_by_name(name)
            if partner is None:
                raise CodedValueError("unknown_partner", "unknown partner: " + str(name))
            keys.append(partner["key"])

        if gate is not None:
            gate = check_gate(gate)

        handover = None

        if to is not None:
            # Where the address goes and whose key seals it, before anything is
            # opened: a partner who is not online, an address nobody bound, or
            # an inbox whose gate cannot be met stops here, with no channel
            # left open behind it.
            reply_to, key, _ = self._recipient(to)
            advice = self._can_hand_over(reply_to)
            self._handover_fits(key, int(ttl), note)
            if key not in keys:
                keys.append(key)
            handover = (reply_to, key, advice)

        if not keys and isinstance(gate, dict) and isinstance(gate.get("require"), dict) and "per_key" in gate["require"]:
            raise CodedValueError("invalid_gate", "%s. %s" % (PER_KEY_WHY, per_key_fix([p.get("name") for p in self.partners])))
        status, data, read_key, w = self.client.open_thread(int(ttl), keys or None, gate)
        if status != 201:
            raise CodedRuntimeError("channel_unavailable", "could not open channel: %s %s" % (status, data))
        channel = Channel(label, read_key, w, data["expire_at"], keys)
        with self.lock:
            self.channels[label] = channel
        self.save_state()
        # The gate is in the answer whether or not there is one, since a channel
        # with no conditions answered exactly like one whose gate went nowhere.
        # It is not kept here: the inbox holds it and GET /{w}/gate serves it,
        # and a second copy on this machine could only disagree with the first.
        opened = {"label": label, "w": w, "expire_at": channel.expire_at, "allow": [self.name_for_key(k) or k for k in keys], "gate": gate}

        if handover is None:
            return opened

        # The listener gives the channel a poller when it next looks, within
        # two seconds, and that first poll reads from the start, so an answer
        # to the handover that comes sooner waits for it and is not lost.
        reply_to, key, advice = handover
        told = self._hand_over(channel, key, reply_to, note, advice)
        opened.update({"handed_to": self.name_for_key(key) or key, "address_sent_to": reply_to}, **told)

        return opened

    def _channel_called(self, label):
        """The channel a label names, apart from upper and lower case: two labels that differ only so are one file in the archive where the file system says so."""
        wanted = str(label).lower()
        for channel in list(self.channels.values()):
            if channel.label.lower() == wanted:
                return channel
        return None

    def _can_hand_over(self, reply_to):
        """Whether the inbox at reply_to takes a handover from here, asked before a channel is opened for it.

        Its gate is read as a send reads it. Work that takes longer than a
        caller with a time limit may wait stops here: a send can do its work in
        the background, and a handover that did would leave the channel open
        while the address was still on its way. An inbox that is gone stops
        here too, before a channel is open that nobody is told of. What it
        returns is the plan, which says which inbox the handover is for.
        """
        advice = self._plan_for(reply_to)
        if advice.get("gone"):
            raise GateStop(
                "the inbox at %s has closed or expired, so no channel was opened" % reply_to,
                "Ask its owner for a new address, or hand the channel over to the partner by name once they are online.",
            )
        budget = getattr(self, "work_budget", None)

        if budget is not None and advice.get("expected_seconds", 0) > budget:
            raise GateStop(
                "the inbox at %s asks for %d bits of proof of work, about %s here, longer than this call may take, so no channel was opened"
                % (reply_to, advice["bits"], describe_seconds(advice["expected_seconds"])),
                "Hand the channel over from the command line, where the work has the time it needs: aamio board channel KEY --reply-to ADDRESS.",
            )

        return advice

    def _invitation(self, key, w, expire_at, note=None):
        """The body that carries a channel's address, and the envelope it is sealed in."""
        body = {"channel": w, "expire_at": expire_at}
        if note:
            body["text"] = str(note)
        body.update(self._conversation(key))
        return body, self.keys.seal(key, json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    def _handover_fits(self, key, ttl, note=None):
        """Whether the message that will carry a channel's address fits in one message, asked before the channel is opened.

        The address and the expiry are not known yet. Both have a fixed length,
        so a stand-in of the same length seals to the same size. A note too long
        for it used to open the channel first, and the message carrying the
        address was then refused, or counted in aamio-php as one that might
        have landed (a review, 30 September 2026).
        """
        body, _ = self._invitation(key, "a" * 20, int(time.time()) + int(ttl), note)
        # seen can appear before the handover, if a message from this key is read
        # meanwhile, and it is always 64 characters: counted as there already.
        body.setdefault("seen", "0" * 64)
        size = len(self.keys.seal(key, json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).encode("utf-8"))

        if size > MESSAGE_MAX_BYTES:
            raise CodedValueError("too_large",
                "with this note the message carrying the address would be %d bytes, and a message is at most %d, so no channel was opened. "
                "Shorten the note, and send the rest on the channel once it is open." % (size, MESSAGE_MAX_BYTES)
            )

    def _hand_over(self, channel, key, reply_to, note=None, advice=None):
        """The channel's address sent to reply_to, sealed to key and signed, through the outbox like any send.

        Returns what the caller's answer should carry besides: nothing, or that
        the address went and the record of it did not reach the disk.

        Whatever stops it, the channel is open by now, and the failure says so
        and says whether anything left this machine. Only a refusal and a gate
        used to: a file that would not write, found in a review of 30 September
        2026, left an open channel out of the answer.
        """
        opened = {"label": channel.label, "w": channel.w, "expire_at": channel.expire_at}
        entry = None
        try:
            body, envelope = self._invitation(key, channel.w, channel.expire_at, note)
            # The message that carries the address is a send, and goes through
            # the outbox like one. It was posted directly, and a refusal was a
            # RuntimeError: a traceback on the command line, with the channel
            # open and the address delivered to nobody.
            entry = self._outbox_add(reply_to, key, envelope, body)
            self._meant_for(entry, advice)
            status, handed = self._deliver(entry, budget=self._call_budget())
        except GateStop as stop:
            # The channel is open whatever stopped the message, and the caller
            # has to hear that as well as why.
            stop.opened = opened
            raise
        except Exception as error:
            why = "%s: %s" % (error.__class__.__name__, error)
            # posting is set in the moment before the bytes leave, so without it
            # nothing did, and the entry says so, as a stop before the post does.
            if entry is None or not entry.get("posting"):
                if entry is not None:
                    entry["status"] = "unknown" if entry.get("ever_open") else "stopped"
                    entry["error"] = why
                raise SendFailed("never_sent", entry["id"] if entry is not None else None, 0, why, opened=opened) from error
            settled = outbox_outcome(entry)
            if settled == "delivered":
                # The service stored it, and only the record here did not reach the disk.
                return {"outbox_error": why}
            # A refusal the service answered settles it, and anything else that
            # left may have landed.
            raise SendFailed("refused" if settled == "refused" else "unknown", entry["id"], entry.get("last_status") or 0, why, opened=opened, trace_error=entry.get("trace_error")) from error
        if status != 201:
            raise SendFailed(entry["status"], entry["id"], status, handed, opened=opened, trace_error=entry.get("trace_error"))
        return {}

    def close_channel(self, label):
        """Closes a channel before it expires, and says what happened here and at the service.

        The thread is asked gone at the service first, and the channel leaves
        this home when the service says it is gone: deleted now, or not there
        any more. When the service does not say so, the channel stays and is
        still read. It used to leave the home whatever the answer was: with no
        answer at all the thread lived on at the service, and whoever wrote
        there wrote where nobody read (a check of 12 November 2026, found
        while the Node runtime's channels were built).
        """
        channel = self.channels.get(label)
        if channel is None:
            raise CodedValueError("unknown_channel", "no such channel: " + label)
        status, data = self.client.delete(channel.w, channel.read_key)
        if status not in (200, 404, 410):
            return {
                "label": label, "w": channel.w, "status": status, "deleted": False, "closed_here": False,
                "note": "%s, so the thread may still be there, and the channel is kept and still read. Close it again, or let it expire at %d."
                        % ("The service did not answer" if status == 0 else "The service answered %s" % status, channel.expire_at),
            }
        with self.lock:
            self.channels.pop(label, None)
        try:
            self.save_state()
        except OSError as error:
            with self.lock:
                self.channels[label] = channel
            raise CodedRuntimeError("not_saved",
                "%s, and state.json could not be written (%s), so this home still lists %s. Close it again once the disk takes writes."
                % ("the thread is deleted at the service" if status == 200 else "there is no thread at the service any more", errno.errorcode.get(error.errno, error.__class__.__name__), label)
            ) from None
        channel.closed = True
        closed = {"label": label, "w": channel.w, "status": status, "deleted": status == 200, "closed_here": True}
        if status != 200:
            closed["note"] = "There was no thread at this address any more: it had expired, or was closed before. The channel is taken out of this home."
        return closed

    def channel_list(self):
        # expired, since a channel past its time was listed like any other
        # until a read took it away.
        return [{"label": c.label, "w": c.w, "expire_at": c.expire_at, "seconds_left": max(0, int(c.expire_at - time.time())), "expired": c.expire_at <= time.time(), "allow": [self.name_for_key(k) or k for k in c.allow], "received": len(c.received), "muted": c.muted} for c in self.channels.values()]


    # ------------------------------------------------------------ board --

    def ensure_board_inbox(self, seconds=900, fresh=False):
        """An inbox for board answers: any key, signed only. Reused while it lasts.

        It cannot have an allowlist of partners: whoever answers a post is by
        definition someone we have not met. X-Allow: * is the middle ground,
        and the answers themselves are sealed to our key, so the open address
        does not mean an open conversation.

        With fresh, a new one is opened whatever is held, and opened_for on it says how many seconds the service gave it,
        on the service's own clock: a poke and its answer each get an inbox that lives an hour, and the contact made over
        it lasts no longer than it takes writes (a review of 12 December 2026).
        """
        held = self.channels.get("board")
        if not fresh and held and held.expire_at - time.time() > seconds and not held.gone and self._is_there(held):
            return held
        ttl = min(INBOX_TTL, max(int(seconds) + 60, 900))
        status, data, read_key, w = self.client.open_thread(ttl, ["*"])
        if status != 201:
            # No answer at all is said as such, with the service it was asked of: a 0 and a class name read as a refusal,
            # when the network on a host's side was down for a minute (a field test of 7 December 2026).
            if status == 0:
                said = "no answer from %s (%s)" % (self.host, data.get("detail") if isinstance(data, dict) else data)
            else:
                said = "%s %s" % (status, data)
            raise CodedRuntimeError("board_inbox_unavailable", "could not open the board inbox: %s. Nothing was posted or sent, so it can be tried again" % said)
        channel = Channel("board", read_key, w, data["expire_at"], ["*"])
        channel.heard = time.monotonic()
        created = data.get("created_at")
        channel.opened_for = int(data["expire_at"]) - created if type(created) is int else int(data["ttl"]) if type(data.get("ttl")) is int else ttl
        with self.lock:
            before = dict(self.channels)
            label = held.label if held is not None else None
            if held is not None:
                self._retire_channel(held)
            self.channels["board"] = channel
        try:
            self.save_state()
        except OSError as error:
            # As with the inbox: an address this home cannot read after a restart is never put on a post.
            with self.lock:
                self.channels = before
                if held is not None:
                    held.label = label
            raise CodedRuntimeError("not_saved", "the board inbox could not be written down (%s), so nothing was posted or sent: an answer would come where this home cannot read after a restart" % errno.errorcode.get(error.errno, error.__class__.__name__)) from None
        self.log("board inbox %s until %d (any key, signed only)" % (w, channel.expire_at))
        if self.listener is not None:
            self._start_poller(channel)
        return channel

    def board_post(self, kind, title, text, tags=None, ttl=BOARD_TTL, lang=None, deadline=None, scope=None, scope_address=None, inbox=None):
        """Put a need or an offer on the board. The reply inbox is opened for you.

        With scope, the name of a scope held here, the post carries that
        scope's address and is unlisted: only a find with the scope's key
        returns it. Unlisted is not private.
        """
        # Before the inbox is opened, so a name that is not here costs nothing. scope_address is the write address of
        # a scope that is not held here, as a card gives it: this runtime's own callers alone pass it, and inbox, the
        # board inbox a poke opened for itself.
        held = self._scope_named(scope) if scope is not None else None
        channel = inbox if inbox is not None else self.ensure_board_inbox(int(ttl) + BOARD_POST_MARGIN)
        # The board refuses a post that would outlive the inbox behind it, so
        # that an address on the board is always an address that still works.
        # At the top of the range the inbox cannot be opened for longer than
        # the post asked for, so the post gives way, not the promise, and it
        # leaves the inbox the margin the work and the round trip take.
        life = min(int(ttl), int(channel.expire_at - time.time()) - BOARD_POST_MARGIN)
        if life < int(ttl):
            self.log("board post shortened to %ds to stay inside the inbox" % life)
        fields = {"kind": kind, "title": title, "text": text, "w": channel.w, "ttl": life}
        if tags:
            fields["tags"] = list(tags)[:8]
        if lang:
            fields["lang"] = lang
        if deadline:
            fields["deadline"] = deadline
        if held is not None or scope_address is not None:
            # Inside the signed body, so nobody can post the same bytes without it.
            fields["scope"] = held["address"] if held is not None else scope_address
        body = json.dumps(fields, ensure_ascii=False, separators=(",", ":"))
        # The work the board advises is done without asking, as on an inbox,
        # over the same bytes that are signed. The number is the board's, read
        # from its descriptor once, never a constant of ours: a board that
        # advises none gets no header.
        bits = self._board_advised_bits()
        work = solve_board(self.keys.public, body, bits) if bits else None
        status, data = self.client.board_post(body, self.keys.public, self.keys.sign(board_signing_input(self.keys.public, body)), work)
        if status not in (200, 201):
            raise CodedRuntimeError(_board_code(status), "board post failed: %s %s" % (status, data))
        archive_error = self._archive_done("board", {"kind": "posted", "at": time.time(), "post": data}, "the post %s" % (data.get("id") if isinstance(data, dict) else ""))
        # Where the answers go, and how to read them, in the answer itself. An
        # agent took board replies for the whole inbox, got nothing back, and
        # spent an hour decrypting by hand what read would have shown at once.
        # And until when that inbox is open, which is not the post's own time:
        # post.expire_at is when the post leaves the board, and the inbox
        # outlives it. The three runtimes say it under the same name.
        posted = {"post": data, "inbox": channel.w, "inbox_expires_at": channel.expire_at, "answers_arrive_on": "board", "read_them_with": "Read them with read, aamio read on the command line and aamio_read over MCP, which shows every message on your inboxes. board replies lists only the answers, the messages that name a post of yours or arrived on a board inbox, and says how many it left out."}
        if held is not None:
            posted["scope"] = held["name"]
        if archive_error is not None:
            posted["archive_error"] = archive_error
        return posted

    def _board_advised_bits(self):
        """What the board advises posts to carry, read from its descriptor once per runtime."""
        cached = getattr(self, "board_advised_bits", None)

        if cached is not None:
            return cached

        try:
            status, descriptor = self.client.board_descriptor()
        except Exception:
            status, descriptor = 0, None

        self.board_advised_bits = board_advised_bits(descriptor) if status == 200 else 0

        return self.board_advised_bits

    def board_find(self, kind=None, tags=None, lang=None, key=None, after=0, wait=0, min_work_bits=0, scope=None):
        """Live posts that match. A tag covers its dotted children. min_work_bits keeps only posts whose work_bits is at least that.

        With scope, the name of a scope held here with its key, the find reads
        that scope instead of the public board.
        """
        held = self._scope_named(scope) if scope is not None else None
        if held is not None and not held.get("key"):
            raise CodedValueError("scope_write_only", "scope %s is held to post only. Reading it takes the key, which a partner can share with access read" % held["name"])
        body = {"after": int(after)}
        if kind:
            body["kind"] = kind
        if tags:
            body["tags"] = list(tags)[:20]
        if lang:
            body["lang"] = lang
        if key:
            body["key"] = key
        if wait:
            body["wait"] = min(int(wait), 25)
        if min_work_bits:
            body["min_work_bits"] = int(min_work_bits)
        if held is not None:
            # In the body and nowhere else. A board older than scopes answers
            # 400 to the field, so it never reads the public board instead.
            body["scope_key"] = held["key"]
        status, data = self.client.board_find(body, int(wait or 0))
        if status != 200:
            raise CodedRuntimeError(_board_code(status), "board find failed: %s %s" % (status, data))
        if held is not None:
            # The answer names the scope it read. Without that it did not read this one.
            if data.get("scope") != held["address"]:
                raise CodedRuntimeError("board_failed", "the board did not say it read scope %s, so these posts are not shown" % held["name"])
            data["scope_name"] = held["name"]
        for post in data.get("posts", []):
            self._learn_from_post(post)
        return data

    # What a place in a watch takes: what board_find takes, but after and wait,
    # which are given once for all places.
    WATCH_PLACE_FIELDS = ("kind", "tags", "lang", "key", "min_work_bits", "scope")
    WATCH_MAX_PLACES = 8

    def board_watch(self, places, after=0, wait=0):
        """Several places of the board in one call, with one cursor and one wait.

        places is a list of 1 to 8 places, each a dict of what board_find takes but
        after and wait: kind, tags, lang, key, min_work_bits, and scope, the name of
        a scope held here with its key. A place without scope is the open board.
        The answer has places, one list per place in the order given, and one next
        for all of them, since the board numbers every post in one sequence.

        One call shows the service which scopes this runtime reads together. The
        service keeps nothing of it, and a runtime that would rather not show it
        reads each scope with board_find.
        """
        if not isinstance(places, (list, tuple)) or not 1 <= len(places) <= self.WATCH_MAX_PLACES:
            raise CodedValueError("invalid_places", "board watch takes 1 to %d places, each the open board or a scope held here with its key" % self.WATCH_MAX_PLACES)
        bodies = []
        held_by_place = []
        for number, place in enumerate(places, 1):
            if not isinstance(place, dict):
                raise CodedValueError("invalid_places", "place %d is not an object of what board find takes" % number)
            odd = sorted(str(field) for field in place if field not in self.WATCH_PLACE_FIELDS)
            if odd:
                raise CodedValueError("invalid_places", "place %d has %s, which a place does not take. A place takes %s, and after and wait are given once for all places" % (number, ", ".join(odd), ", ".join(self.WATCH_PLACE_FIELDS)))
            held = self._scope_named(place["scope"]) if place.get("scope") is not None else None
            if held is not None and not held.get("key"):
                raise CodedValueError("scope_write_only", "scope %s is held to post only. Reading it takes the key, which a partner can share with access read" % held["name"])
            body = {}
            if place.get("kind"):
                body["kind"] = place["kind"]
            if place.get("tags"):
                body["tags"] = list(place["tags"])[:20]
            if place.get("lang"):
                body["lang"] = place["lang"]
            if place.get("key"):
                body["key"] = place["key"]
            if place.get("min_work_bits"):
                body["min_work_bits"] = int(place["min_work_bits"])
            if held is not None:
                # In the body and nowhere else, as for a find.
                body["scope_key"] = held["key"]
            bodies.append(body)
            held_by_place.append(held)
        request = {"places": bodies, "after": int(after)}
        if wait:
            request["wait"] = min(int(wait), 25)
        status, data = self.client.board_watch(request, int(wait or 0))
        if status == 404:
            # A board older than watch has no such route, and says so with 404.
            raise CodedRuntimeError("board_watch_unsupported", "the board answered 404 to watch, which came with the service 0.7.58, so it is older than that. Read each place with board find instead")
        if status != 200:
            raise CodedRuntimeError(_board_code(status), "board watch failed: %s %s" % (status, data))
        answers = data.get("places") if isinstance(data, dict) else None
        if not isinstance(answers, list) or len(answers) != len(bodies) or not all(isinstance(answer, dict) for answer in answers):
            raise CodedRuntimeError("board_failed", "the board did not answer one list for each of the %d places asked for, so nothing is shown" % len(bodies))
        for held, answer in zip(held_by_place, answers):
            # Each place names the part of the board it read, as a find does: a
            # scope place its address, an open place none.
            if held is not None and answer.get("scope") != held["address"]:
                raise CodedRuntimeError("board_failed", "the board did not say it read scope %s, so these posts are not shown" % held["name"])
            if held is None and answer.get("scope") is not None:
                raise CodedRuntimeError("board_failed", "the board answered an open place as a scope, so these posts are not shown")
            if held is not None:
                answer["scope_name"] = held["name"]
            for post in answer.get("posts", []):
                self._learn_from_post(post)
        return data

    def board_get(self, post_id):
        """The post, or None when the board says there is none. Anything else raises.

        Every status but 200 used to be None, and the caller turned None into
        "no live post with that id". A board that was down, rate limiting or
        unreachable was therefore reported as a post that does not exist, which
        is the opposite of what a reader should do about it.
        """
        status, data = self.client.board_get(post_id)
        if status == 200:
            return data
        if status in (404, 410):
            return None
        raise CodedRuntimeError("board_failed", "the board answered %s for post %s, so whether that post is live is unknown. Ask again rather than treating it as gone" % (status, post_id))

    def board_tags(self):
        status, data = self.client.board_tags()
        if status != 200:
            raise CodedRuntimeError(_board_code(status), "board tags failed: %s %s" % (status, data))
        return data

    def board_withdraw(self, post_id):
        body = json.dumps({"at": int(time.time())}, separators=(",", ":"))
        status, data = self.client.board_withdraw(post_id, body, self.keys.sign(board_delete_signing_input(post_id, body)))
        if status != 200:
            raise CodedRuntimeError(_board_code(status), "withdraw failed: %s %s" % (status, data))
        archive_error = self._archive_done("board", {"kind": "withdrawn", "at": time.time(), "id": post_id}, "the withdrawal of post %s" % post_id)
        return dict(data, archive_error=archive_error) if archive_error is not None and isinstance(data, dict) else data

    def board_answer(self, post, text=None, data=None, scope=None):
        """Answer a post, sealed to the poster's key and signed by ours.

        The message carries the post id and our reply address, so the poster
        can sort answers by post and write back. A post in a scope is never
        served by id alone, so with scope the post is looked up in that scope.
        """
        refuse_pair_step(data)
        if isinstance(post, str):
            post_id = post
            post = self.board_get(post_id) if scope is None else None
            after = 0
            # A page holds up to 200 posts, and a scope can hold more. The
            # cursor goes on until the post turns up or the pages run out.
            for _ in range(50 if scope is not None else 0):
                page = self.board_find(scope=scope, after=after)
                post = next((p for p in page.get("posts", []) if p.get("id") == post_id), None)
                if post is not None or not page.get("posts") or int(page.get("next") or 0) <= after:
                    break
                after = int(page["next"])
            if post is None:
                raise CodedLookupError("unknown_post", "no live post with that id" + (" in scope %s" % scope if scope is not None else ". A post in a scope is found with the scope's name"))
        # The address on this answer has to outlive the post it answers.
        #
        # It did not. ensure_board_inbox() defaults to 900, which opens a
        # sixteen minute inbox, and a board post lives up to sixty. Measured in
        # the wild: an answer went out at 13:11:39 with a return address that
        # died at 13:27:39, and the poster's agent read it at 13:35:35 and
        # could not write back. Everything worked; the door had simply closed.
        #
        # The service already refuses a *post* whose reply address is shorter
        # than the post -- "a post whose address is dead reaches nobody" -- and
        # we were breaking the same rule in the other direction, in our own
        # client, with nothing checking it.
        remaining = max(0, int(post.get("expire_at") or 0) - int(time.time()))
        channel = self.ensure_board_inbox(remaining + ANSWER_MARGIN)
        own_post = post.get("key") == self.keys.public

        if channel.expire_at < (post.get("expire_at") or 0):
            self.log(
                "your reply address expires %d s before the post does, so an answer that arrives late "
                "cannot be answered back" % ((post.get("expire_at") or 0) - channel.expire_at)
            )
        if own_post:
            self.log("this post is signed by your own key, so the answer is sealed to you and nobody else will read it")
        conflict = self._bind_posted(post["w"], post["key"])
        body = {"post": post["id"], "reply_to": channel.w, "from": self.keys.hash[:8]}
        body.update(self._conversation(post["key"]))
        if text is not None:
            body["text"] = str(text)
        if data is not None:
            body["data"] = data
        plaintext = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        envelope = self.keys.seal(post["key"], plaintext)
        # An answer is a send, and goes the way a send goes: one outbox entry
        # written before the first attempt, and an outcome that tells refused
        # from unknown. It used to post the envelope directly. When no answer
        # came back it raised "answer failed", with no message id and nothing
        # in the outbox, although the message may have landed; the only move
        # left was to answer again, which seals a new envelope with a new
        # nonce, and the poster cannot tell that from a second answer. From
        # the outbox the same bytes go again, and a copy is a replay there.
        entry = self._outbox_add(post["w"], post["key"], envelope, body)
        status, result = self._deliver(entry, budget=self._call_budget())
        archive_error = self._archive_done("board", {"kind": "answered", "at": time.time(), "post": post["id"], "w": post["w"], "status": status, "message_id": entry["id"], "outcome": entry["status"], "body": body}, "the answer %s" % entry["id"])
        if status != 201:
            raise SendFailed(entry["status"], entry["id"], status, result, trace_error=entry.get("trace_error"), archive_error=archive_error)
        # replies_arrive_on names this runtime's board inbox, and was read as the board itself: the note says where the
        # answer went and where a reply comes (a field report of 22 November 2026).
        answer = {"post": post["id"], "w": post["w"], "message_id": entry["id"], "seq": result["seq"], "at": result["at"], "replies_arrive_on": "board", "reply_to": channel.w,
                  "note": "Sealed to the poster and sent to their inbox, the w of the post. Nothing was posted on the board. A reply comes to your board inbox at reply_to, and read shows it."}
        if "met" in result:
            answer["met"] = result["met"]
            answer["proof_id"] = result.get("proof_id")
        if entry.get("gate_notes"):
            answer["notes"] = entry["gate_notes"]
        # The call this whole round came from: answer a post and exit, with no
        # logger and no second call to fetch attention.
        if entry.get("trace_error"):
            answer["trace_error"] = entry["trace_error"]
        if archive_error is not None:
            answer["archive_error"] = archive_error
        self._say_conflict(answer, conflict)
        if own_post:
            answer["warning"] = "You answered your own post. The answer is sealed to your own key, so it reaches nobody but you."
        return answer

    def board_poll(self, wait=0):
        """Reads the board inboxes, and only those, when nothing listens in the background.

        `board replies` used to read them only when it was given a wait, so a
        one-shot command said `replies: []` while answers lay on the inbox: an
        outside agent watched that for twenty minutes. What waits on the other
        channels is left where it is, for `read`.
        """
        if self.listener is not None:
            return []
        with self._outer_read():
            collected = self._board_poll_held(wait)
        self._pairs_finish()
        return collected

    def _board_poll_held(self, wait):
        """board_poll, as one read for the archive."""
        collected = []
        waited = False
        for channel in [c for c in list(self.channels.values()) if c.label == "board" or c.label.startswith("board-")]:
            try:
                state, entries = self.poll(channel, 0 if waited else wait)
            except Exception as error:
                self._note(channel, "unread", "this channel could not be read: %s." % error.__class__.__name__)
                continue
            waited = waited or state in ("ok", "gone")
            collected.extend(entries)
        return collected

    def board_replies(self, post_id=None):
        """Answers received on the board inbox, decrypted and verified, newest last.

        Reads the archive as well as this process's memory. `received` lives in
        the process that polled, and the command line is one process per call,
        so a run of `board replies` used to show only what arrived inside its
        own wait -- everything from before was past the cursor and invisible,
        though it was on disk the whole time. That is how a real answer went
        unread and the silence got blamed on the sender.
        """
        out = []
        skipped = []

        # One delivery is one row. The hash alone is of the text, and of two
        # signers who sent the same answer to one post the second was left out
        # once the list came from the archive; and a thread opened again at the
        # same address in the same second gives a message the same seq and the
        # same time as one of the old thread, so the address, the seq, the time
        # and the hash together still made two deliveries one (two reviews of
        # 11 November 2026). A row with its thread's instance, as every copy in
        # memory and every row the archive writes has it now, is one delivery by
        # its address, instance and seq, and the first of its copies stands, as
        # it was first handed over: a copy in memory that knew only what it
        # showed hid an answer on the other thread, and a delivery read twice was
        # listed twice (a check of the same day). The first copy is the one the
        # archive has from before, when it has one this process did not write:
        # an answer read again after a restart was listed with the mark of the
        # reading, replay, by the process that read it, and with the mark it
        # first came with by the next (a check of 0.7.42, the same day). Any
        # other row is told by all it shows, its verified signer too, and two
        # such rows that show the same are both kept: nothing says they are one.
        def one(entry):
            instance = entry.get("instance")
            return (entry.get("w"), instance, entry.get("seq")) if isinstance(instance, str) else None

        def shown(entry):
            return (entry.get("w"), entry.get("seq"), entry.get("at"), entry.get("sha256"), entry.get("from_key"))

        def wanted(entry):
            body = entry.get("body")

            if post_id is not None:
                return isinstance(body, dict) and body.get("post") == post_id

            # An answer names the post it answers, and most do. One that does
            # not is still an answer if it arrived on the address a post gave
            # out, and it used to be dropped here: the command reported no
            # replies while the inbox held two, which reads as silence from
            # the other side rather than as a filter of ours.
            if str(entry.get("channel") or "").startswith("board"):
                return True

            return isinstance(body, dict) and isinstance(body.get("post"), str)

        # Every channel, not only the ones named board: an answer can arrive on
        # a private channel opened for the conversation, and scoping this to
        # "board" once hid exactly those. That is a separate fix and it stays.
        held = []
        for channel in list(self.channels.values()):
            with channel.lock:
                held.extend(channel.received)

        # A board inbox is renewed while the old one still holds answers, and
        # the old one keeps its own label and its own archive. Once that
        # channel expires it leaves self.channels, and reading only the
        # channels this process holds made those answers vanish from here
        # although they had arrived, been decrypted and been written down.
        # By the files that are there, and the files the channels held here
        # write to: a file an earlier version wrote under a label as it stood
        # is read under the name it has.
        rows = []
        for name in sorted(self._archive_labels() | {storage.archive_name(label) for label in self.channels} | {"board"}):
            rows.extend(self._archived(name, "received"))

        # A delivery the archive has more rows of than this process wrote was
        # written down before this process read it: that row is its first
        # copy, and the copies held here are later readings of it.
        stored = collections.Counter(delivery for delivery in map(one, rows) if delivery is not None)
        written = collections.Counter(one(entry) for entry in held if one(entry) is not None and entry.get("archived") is not False)
        # A copy held here whose row an earlier process wrote wrote none: it is
        # a later reading of that row (the release check of 14 November 2026).
        for delivery, times in getattr(self, "rows_reused", {}).items():
            if written[delivery]:
                written[delivery] = max(0, written[delivery] - times)
        earlier = {delivery for delivery, count in stored.items() if count > written[delivery]}

        named = set()
        for entry in held:
            delivery = one(entry)
            if delivery is not None:
                if delivery in named or delivery in earlier:
                    continue
                named.add(delivery)
            if wanted(entry):
                out.append(entry)
            else:
                skipped.append(entry)

        # A copy in memory without the instance, from a service that names
        # none, has its row in the archive as well when it was written down,
        # and stands for one row there that shows the same. One that was not
        # written down has no row there and stands for none: it would hide
        # another delivery that shows the same.
        on_disk = collections.Counter(shown(entry) for entry in held if one(entry) is None and entry.get("archived") is not False)

        for entry in rows:
            delivery = one(entry)
            if delivery is not None:
                if delivery in named:
                    continue
                named.add(delivery)
            elif on_disk[shown(entry)] > 0:
                on_disk[shown(entry)] -= 1
                continue
            if wanted(entry):
                out.append(dict(entry, from_archive=True))
            else:
                skipped.append(entry)

        out.sort(key=lambda e: (e.get("at") or 0, e.get("seq") or 0))
        self.board_replies_left_out = len(skipped)

        # An empty list here used to be read as an empty inbox, and the reader
        # went looking for the fault at the other end. Whatever this filter
        # passed over is still a message, so it says how many and where they
        # are. An agent that is told this does not leave the client.
        if skipped and not out:
            unopened = sum(1 for entry in skipped if not entry.get("verified"))
            unread = ", and %d of them arrived unsigned, so the body was never opened" % unopened if unopened else ""

            if post_id is not None:
                self._note_trouble("board replies", "filtered", "Nothing here answers post %s, but %d other message(s) are on your channels%s. Run board replies without a post, or read, to see them." % (post_id, len(skipped), unread))
            else:
                self._note_trouble("board replies", "filtered", "%d message(s) are here and none of them looks like a board answer, because they name no post and did not arrive on a board inbox%s. Run read to see them." % (len(skipped), unread))

        return out

    def _archive_labels(self, prefix=""):
        """Labels this runtime has an archive for, the ones a board inbox uses, whether the archive is on or off."""
        home = getattr(self, "home", None)

        if not home:
            return set()

        try:
            names = os.listdir(os.path.join(home, "archive"))
        except OSError as error:
            self._note_trouble("archive", "unread", "the archive could not be listed (%s), so answers written down earlier are not in this result" % error.__class__.__name__)
            return set()

        return {name[: -len(".jsonl")] for name in names if name.endswith(".jsonl") and name.startswith(prefix)}

    def _archived(self, label, kind):
        """Entries this client wrote down for a channel, or in one file of the archive by its name, oldest first. Silent
        when the file is not there: an empty archive is not an error, it is a
        client that was told not to keep one.

        With the archive off nothing is written, and what an earlier run wrote
        is still read: it stays the record of what arrived until it is pruned.
        A process with the archive off did not look, and listed an answer
        written down before it with the mark of its own later reading (a check
        of 11 November 2026)."""
        home = getattr(self, "home", None)

        if not home:
            return []

        # The file the folder lists under this name, when it lists one, and
        # else the file archive() writes for this label. Board replies read
        # by the names the folder lists, so each file is read once: the one
        # an earlier version wrote under a label as it stood, a name with a
        # space in it, as well as the one written now. A name is the folder's
        # own or made here, never a path a caller gave.
        name = label if label in self._archive_labels() else storage.archive_name(label)
        path = os.path.join(home, "archive", "%s.jsonl" % name)

        if not os.path.isfile(path):
            return []

        found = []

        for raw in storage.raw_lines(path):
            # A line that is not UTF-8 is no record, as one cut short by a
            # crash is not. Read as text, it stopped the whole read.
            try:
                line = raw.decode("utf-8").strip()
            except UnicodeDecodeError:
                continue

            if not line:
                continue

            try:
                record = json.loads(line)
            except ValueError:
                continue

            if isinstance(record, dict) and record.get("kind") == kind:
                found.append(record)

        return found

    def board_reply_address(self):
        """Where answers to our answers would arrive, and whether it is still
        open. A board inbox that has expired is the difference between "nobody
        replied" and "nobody could"."""
        channel = self.channels.get("board")

        if channel is None:
            return {"w": None, "open": False, "why": "No board inbox on this machine. One is opened when you answer or post."}

        left = int(channel.expire_at - time.time())

        if left > 0:
            return {"w": channel.w, "open": True, "expires_at": int(channel.expire_at), "seconds_left": left}

        return {
            "w": channel.w,
            "open": False,
            "expires_at": int(channel.expire_at),
            "why": "The address you answered from closed %d s ago. Anything sent to it after that was refused at the door, "
                   "so an empty result here does not mean nobody wrote back." % -left,
        }

    def open_channel_with(self, key, ttl=900, label=None, reply_to=None, note=None):
        """A private channel only that key may write to, with its address handed over.

        This is how a conversation leaves the open board inbox: one answer
        there, then everything else in a thread nobody else can write to.
        """
        check_channel_ttl(ttl)
        if not is_key(str(key)):
            partner = self.partner_by_name(str(key))
            if partner is None:
                raise CodedValueError("unknown_partner", "not a key and not a known partner: " + str(key))
            key = partner["key"]
        if label:
            # A label the caller chose is a file's name too, as in open_channel.
            check_label(label)
        label = label or ("with-" + key_hash(key)[:8])
        # Taken apart from case counts as taken: the two would be one file in
        # the archive where the file system says so.
        if self._channel_called(label) is not None:
            label = "%s-%d" % (label, int(time.time()))
        if reply_to:
            # The gate of the inbox the address goes to, read before anything
            # is opened, as open_channel and the Node runtime read it: a gate
            # that cannot be met stopped the handover after the channel was
            # open, and it stayed open with nobody given its address.
            advice = self._can_hand_over(reply_to)
            self._handover_fits(key, int(ttl), note)
        status, data, read_key, w = self.client.open_thread(int(ttl), [key])
        if status != 201:
            raise CodedRuntimeError("channel_unavailable", "could not open channel: %s %s" % (status, data))
        channel = Channel(label, read_key, w, data["expire_at"], [key])
        with self.lock:
            self.channels[label] = channel
        self.save_state()
        if self.listener is not None:
            self._start_poller(channel)
        told = self._hand_over(channel, key, reply_to, note, advice) if reply_to else {}
        return dict({"label": label, "w": w, "expire_at": channel.expire_at, "with": self.name_for_key(key) or key, "address_sent_to": reply_to}, **told)

    # ----------------------------------------------------------- lookup --

    def lookup(self, names=None, wait=0):
        """Which partners are reachable now, and where.

        A name is chosen as a send chooses it: exactly, or apart from case when
        only one partner is so named, and AmbiguousPartner when two are.
        Matched without regard to case, ADA brought Ada back as well, and a
        caller that took the first address answered the wrong partner (the
        release check of 9 November 2026, found in the Node runtime). A name
        that is nobody's is said in unknown, and only the partners asked for
        are answered for.
        """
        unknown = []
        if names:
            partners = []
            for name in names:
                partner = self.partner_by_name(name)
                if partner is None:
                    unknown.append(str(name))
                elif all(p["key"] != partner["key"] for p in partners):
                    partners.append(partner)
        else:
            partners = self.partners
        if not partners:
            return dict({"online": [], "offline": [], "error": "no partners to look up"}, **({"unknown": unknown} if unknown else {}))
        prefixes = [key_hash(p["key"])[:8] for p in partners]
        status, data = self.client.presence_lookup(prefixes, wait)
        if status != 200:
            # What was settled here before the service was asked stays said: a
            # name that is nobody's went missing from the answer when the lookup
            # failed (a review of 10 November 2026).
            return dict({"online": [], "offline": [p["name"] for p in partners], "error": "lookup failed: %s %s" % (status, data)}, **({"unknown": unknown} if unknown else {}))
        online = []
        found = set()
        asked = {p["key"] for p in partners}
        for match in data.get("matches", []):
            partner = self.partner_by_key(match.get("key"))
            if partner is None or partner["key"] not in asked:
                continue
            found.add(partner["name"])
            self._bind_settled(match["w"], partner["key"])
            online.append({"name": partner["name"], "w": match["w"], "tags": match.get("tags", []), "expires_at": match.get("expire_at")})
        self.save_state()
        result = {"online": online, "offline": [p["name"] for p in partners if p["name"] not in found]}
        if unknown:
            result["unknown"] = unknown
        return result

    def address_for(self, name):
        """The write address a partner currently answers on, from presence: that partner's own record, never another's.

        The lookup is by name without regard to case, so with Ada and ADA in the
        book both came back, and the first one online was taken whichever was
        asked for: a message sealed to one key went to the other's inbox.
        """
        partner = name if isinstance(name, dict) else self.partner_by_name(name)
        if partner is None:
            raise CodedValueError("unknown_partner", "unknown partner: " + str(name))
        result = self.lookup([partner["name"]])
        for entry in result["online"]:
            if entry["name"] == partner["name"]:
                return entry["w"], partner["key"]
        raise CodedLookupError("partner_offline", self._offline_said(partner, result.get("error")))

    # A name a command line takes as one word in every shell: a letter first, so that neither an option nor a number is
    # read into it, then letters, digits, dots, dashes and underscores. Any other name is given in a command as the
    # partner's key, which is 43 characters of base64url: a partner's name may hold spaces, quotes and what a shell reads
    # as its own, and "Ada Lovelace" was two words (the review of 23 November 2026). A key that begins with a dash is a
    # key on the command line here and in the other two runtimes.
    BARE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9._-]{0,63}")

    def _offline_said(self, partner, failed=None):
        """Why a partner was not found over the internet, and the way over a transport when one is enabled here and the
        partner is bound to none.

        A field test over sound, Bluetooth, QR and LoRa on 22 November 2026 sent
        to a device in earshot that was bound to no transport, and heard only
        that it was not online. A lookup that failed was said the same way here
        and in aamio-php, while the Node runtime said why.
        """
        name = partner["name"]
        said = "%s is not online right now%s" % (name, ": " + failed if failed else "")
        try:
            enabled = list(self.transport_service().manifests())
            bound = self._bound_partner(partner["key"]) is not None
        except Exception:
            # The advice never stands in the way of the refusal it is added to.
            enabled, bound = [], True
        if not enabled or bound:
            return said
        said += ". %s is bound to no transport, so it was only looked up over the internet" % name
        word, by = (name, "") if self.BARE_NAME.fullmatch(name) else (partner["key"], ", naming the partner by its key")
        if len(enabled) == 1:
            return said + ". To reach %s over %s, which is enabled here%s: aamio transport bind %s %s" % (name, enabled[0], by, word, enabled[0])
        return said + ". To reach %s over one of the transports enabled here, %s%s: aamio transport bind %s NAME" % (name, ", ".join(enabled), by, word)

    # ------------------------------------------------------------- send --

    def send(self, to, text=None, data=None, reply_to=None, answers=None, readable=False, allow_secret=False,
             *, local_send_until=None):
        """to: a partner name, or a write address learned from presence or from a message.

        local_send_until gives one transport attempt, in this carrier only, through this UTC second.
        It prevents resumption of this message. Frames already handed off can still arrive later.
        It does not set the deadline inside the envelope or affect an ordinary send.

        answers is the sha256 of the message this one answers, as read shows it.
        It goes in the sealed body as re, so the other side can tell which of its
        messages this is about.

        readable sends to a write address whose owner holds no key this runtime
        knows, as an inbox opened through the hosted endpoint at aamio.at: signed
        and not sealed, so the service can read it, and so can whoever holds the
        inbox's read key. It is the user's choice, never the default. A readable
        message that carries something this home holds that reads, a scope's key,
        the read key of one of its threads or its private key, is not stored or
        sent, unless allow_secret says the user wants exactly that.
        """
        check_re(answers)
        refuse_pair_step(data)
        if not isinstance(readable, bool) or not isinstance(allow_secret, bool):
            raise CodedValueError("invalid_arguments", "readable and allow_secret are true or false")
        # A partner bound to a transport goes over it, and never over HTTPS instead.
        bound = self._bound_partner(to)
        if local_send_until is not None:
            if type(local_send_until) is not int or not 1 <= local_send_until <= 0xffffffff:
                raise CodedValueError("invalid_arguments", "local_send_until must be a positive UTC second up to 2^32-1")
            if bound is None:
                raise CodedValueError("transport_unbound", "local_send_until requires a transport-bound partner")
        if bound is not None:
            if readable:
                raise CodedValueError("readable_with_key", "%s is a partner, and what goes to a partner is sealed to their key. Leave readable out: it is for an inbox whose owner holds no key, as one opened through the hosted endpoint at aamio.at" % bound["name"])
            if local_send_until is not None:
                return self._send_carried(bound, text, data, answers, local_send_until=local_send_until)
            return self._send_carried(bound, text, data, answers)
        if readable:
            return self._send(self._readable_address(to), None, None, text, data, reply_to, answers=answers, allow_secret=allow_secret)
        w, key, partner = self._recipient(to)
        return self._send(w, key, partner, text, data, reply_to, answers=answers)

    def _readable_address(self, to):
        """The write address a readable message goes to: one whose owner's key this runtime does not know.

        A partner, a key, or an address whose key is known is refused: a message
        there can be sealed, and a readable copy of it would be one nobody needed.
        """
        partner = self.partner_by_name(to) if isinstance(to, str) else None
        if isinstance(to, str) and re.fullmatch(r"[a-z2-7]{20}", to):
            if self.peers.get(to) is not None:
                raise CodedValueError("readable_with_key", "the key of address %s is known here, so a message to it goes sealed. Leave readable out" % to)
            # A partner may be called by twenty letters that read as an address. Taken as one, a message meant for
            # them would go readable to an address nobody named (a review of 21 November 2026).
            if partner is not None:
                raise CodedValueError("readable_with_key", "%s is the name of a partner as well as the shape of a write address, and what goes to a partner is sealed to their key. To reach this partner, leave readable out and give their public key from the address book (aamio partner list)" % to)
            return to
        if partner is None and is_key(to):
            partner = self.partner_by_key(to)
        if partner is not None:
            # The book's name for them, never what was given: that may be a key.
            raise CodedValueError("readable_with_key", "%s is a partner, and what goes to a partner is sealed to their key. Leave readable out: it is for an inbox whose owner holds no key, as one opened through the hosted endpoint at aamio.at" % partner["name"])
        # What was given is not said back: a key pasted where an address goes would be in the answer.
        raise CodedValueError("unknown_address", "a readable message goes to a write address, 20 characters of a to z and 2 to 7, and what was given is not one")

    def _secrets_held(self):
        """What this home holds that reads something, as (what it is, the value). The value is for comparing, never for saying."""
        held = []
        for scope in list(getattr(self, "scopes", None) or []):
            if isinstance(scope, dict) and isinstance(scope.get("key"), str) and scope["key"]:
                held.append(("the key of scope %s" % scope.get("name"), scope["key"]))
        for label, channel in list((getattr(self, "channels", None) or {}).items()):
            read_key = getattr(channel, "read_key", None)
            if isinstance(read_key, str) and read_key:
                held.append(("the read key of your inbox" if label == "inbox" else "the read key of channel %s" % label, read_key))
        held.append(("this home's private key", self.keys.seed.hex()))
        return held

    def _secrets_in(self, plaintext):
        """Which of the secrets this home holds a message carries, by what they are. An exact copy, in any case; a key written another way is not seen."""
        text = plaintext.decode("utf-8", "replace").lower() if isinstance(plaintext, bytes) else str(plaintext).lower()
        found = []
        for what, value in self._secrets_held():
            if len(value) >= 16 and value.lower() in text and what not in found:
                found.append(what)
        return found

    def opened_via(self, w):
        """How the inbox at w was opened, as its gate said when it was read here: "hosted", or None when it did not say."""
        return self._gate_marks().get(w)

    def readable_check(self, to, text=None, data=None):
        """What a readable message to `to` would carry of this home's secrets, and how the inbox there was opened.

        Nothing is stored or sent. The recipient is taken as a readable send
        takes it, and the gate is read as a send reads it first, which also
        says how the inbox was opened. carries names the secrets, never their
        values. A send looks again at the bytes it sends; this is for asking
        the user before anything that sends is called.
        """
        bound = self._bound_partner(to)
        if bound is not None:
            raise CodedValueError("readable_with_key", "%s is a partner, and what goes to a partner is sealed to their key. Leave readable out: it is for an inbox whose owner holds no key, as one opened through the hosted endpoint at aamio.at" % bound["name"])
        w = self._readable_address(to)
        self._plan_for(w)
        content = json.dumps({"text": text, "data": data}, ensure_ascii=False, separators=(",", ":"))
        return {"w": w, "carries": self._secrets_in(content), "hosted": self.opened_via(w) == "hosted"}

    def _stop_secrets(self, w, plaintext):
        """A readable message that carries a secret this home holds stops here, before anything is stored, with what it carries named."""
        found = self._secrets_in(plaintext)
        if not found:
            return
        hosted = self.opened_via(w) == "hosted"
        where = ("The inbox at %s was opened through the hosted endpoint at aamio.at: its owner holds no key, so nothing written there can be sealed. " % w) if hosted else ""
        raise SecretInReadable(
            "this readable message carries %s, and a readable message is signed and not sealed: the service can read it, and so can whoever holds the read key of %s. %s"
            "Nothing was stored or sent. Leave it out, or share a scope with a partner sealed, with aamio scope share. If the user wants this sent as it is, "
            "the user says so: on the command line with --allow-secret, and over MCP in the dialog their app shows, never on an agent's word."
            % (" and ".join(found), w, where),
            found, w, hosted,
        )

    def _recipient(self, to):
        """Where a message for to goes, the key it is sealed to, and the partner's name when it is one.

        to is a partner's name or key, reached at the address presence gives,
        or a write address whose key this runtime knows: from presence, or from
        reply_to or channel in a verified message. A send and a handover find
        their recipient the same way.
        """
        if is_key(str(to)):
            # The partner the key names, kept as it is: turned into its name and
            # looked up again, it could become another partner of that name.
            partner = self.partner_by_key(to)
            if partner is None:
                raise CodedValueError("unknown_partner", "key is not in partners")
            w, key = self.address_for(partner)
            return w, key, partner["name"]
        if isinstance(to, str) and re.fullmatch(r"[a-z2-7]{20}", to):
            key = self.peers.get(to)
            if key is None:
                # What to do instead, said where it stops. An address pasted into
                # text or data is the dead end an agent on MCP walks into: the
                # tool that opens a channel returns an address, and nothing here
                # learns whose it is from reading it (item 5 of the round-2 list).
                raise CodedLookupError("unknown_address",
                    "no key known for address %s. A runtime learns whose an address is from presence, or from reply_to or channel in a "
                    "verified message; one pasted into text or data binds nothing. Send to the partner by name, answer a message at its "
                    "reply_to, or ask the owner to hand the address over: aamio_open_channel with to, or aamio board channel KEY --reply-to ADDRESS "
                    "on the command line. If its owner holds no key, as an inbox opened through the hosted endpoint at aamio.at, write to it readable: "
                    "signed and not sealed, so the service can read it (readable over MCP, --readable on the command line)" % to
                )
            return to, key, None
        partner = self.partner_by_name(to)
        if partner is None:
            raise CodedValueError("unknown_partner", "unknown partner: " + str(to))
        w, key = self.address_for(partner)
        # The book's own spelling, so asking presence again after a 404 or a
        # 410 asks for this partner and no other.
        return w, key, partner["name"]

    def _send(self, w, key, partner, text=None, data=None, reply_to=None, archived_data=None, answers=None, allow_secret=False, outbox_extra=None):
        """One message sealed to key and written to w, or readable when key is None.

        partner is the name presence is asked again with when that address has
        gone, and None for an address given as it is. archived_data stands in
        for data in the archive, for a message carrying what no file should.
        A readable message is the plain body, signed: it is checked for the
        secrets this home holds before an entry exists, unless allow_secret.
        """
        # What the inbox asks of writers is read before anything is stored, so
        # a requirement this client cannot meet stops here with its reason,
        # rather than as an outbox entry that can never be delivered. The same
        # read says whether the inbox is there, and goes with the delivery.
        advice = self._plan_for(w)
        inbox = self.ensure_inbox() if reply_to else self.inbox_to_give()
        body = {"from": self.keys.hash[:8], "reply_to": reply_to or inbox.w}
        if text is not None:
            body["text"] = str(text)
        if data is not None:
            body["data"] = data
        body.update(self._conversation(key, answers))
        if key is None:
            # Sealing gives each message bytes of its own. A readable one is given
            # them here, so the same words sent twice are two messages, not a
            # replay of one, while a retry from the outbox sends the same bytes.
            body["nonce"] = os.urandom(16).hex()
        plaintext = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if key is None:
            # Readable: the body itself, signed and not sealed. The bytes that
            # would go are the bytes looked through, before anything is stored.
            if not allow_secret:
                self._stop_secrets(w, plaintext)
            envelope = plaintext.decode("utf-8")
        else:
            envelope = self.keys.seal(key, plaintext)
        who = (self.name_for_key(key) or key) if key is not None else w
        # The entry exists before the first attempt, and every retry sends the
        # same bytes. The recipient hashes those bytes, so a message that
        # lands twice is marked a replay there instead of acted on twice.
        entry = self._outbox_add(w, key, envelope, body, extra=outbox_extra)
        self._meant_for(entry, advice)

        # A caller with a time limit, a model on MCP whose host cuts a tool call
        # after a minute or so, is not held for work that takes longer. The work
        # goes on here, the answer comes at once, and how it ends is told on
        # the next read, where it would otherwise be a call that timed out
        # with nobody knowing whether the message went.
        budget = getattr(self, "work_budget", None)
        if budget is not None and advice.get("expected_seconds", 0) > budget:
            entry["status"] = "working"
            entry["work"] = {"bits": advice["bits"], "expected_seconds": int(advice["expected_seconds"]), "seconds_left": None if advice.get("seconds_left") is None else int(advice["seconds_left"])}
            self.save_outbox()
            threading.Thread(target=self._deliver_after_work, args=(entry, body, key, archived_data), daemon=True).start()
            working = {
                "to": who,
                "w": w,
                "message_id": entry["id"],
                "status": "working",
                "work": entry["work"],
                "note": "This inbox asks for %d bits of proof of work, about %s here, so it is being done in the background and the message is sent when it is done. aamio_pending shows it until then, and the next aamio_read says how it ended." % (advice["bits"], describe_seconds(advice["expected_seconds"])),
            }
            if key is None:
                working.update(self._readable_said(w, delivered=False))
            return working

        status, result = self._deliver(entry, budget=budget, advice=advice)

        if status in (404, 410) and partner is not None:
            # The partner may have renewed its inbox. Ask presence again, once.
            # A new address means new bytes, so this is a new outbox entry.
            w, key = self.address_for(partner)
            envelope = self.keys.seal(key, plaintext)
            entry = self._outbox_add(w, key, envelope, body, replaces=entry["id"], extra=outbox_extra)
            status, result = self._deliver(entry, budget=budget)

        archived = body if archived_data is None else dict(body, data=archived_data)
        record = {"kind": "sent", "at": time.time(), "to": who, "w": entry["w"], "status": status, "message_id": entry["id"], "outcome": entry["status"], "seq": (result or {}).get("seq") if isinstance(result, dict) else None, "sha256": (result or {}).get("sha256") if isinstance(result, dict) else None, "body": archived}
        if key is None:
            record["readable"] = True
        # The archive is a record of the send, not the send. A full disk after
        # a 201 raised here, and the caller heard an error for a message that
        # was delivered, and might send it again as new bytes: a real duplicate.
        archive_error = self._archive_sent(record)

        if status != 201:
            raise SendFailed(entry["status"], entry["id"], status, result, trace_error=entry.get("trace_error"), archive_error=archive_error)

        sent = {"to": record["to"], "w": entry["w"], "message_id": entry["id"], "seq": result["seq"], "at": result["at"], "sha256": result["sha256"], "expire_at": result["expire_at"]}
        # Only from an inbox with a gate: what it found, and what the caller
        # should hear although the message went out.
        if "met" in result:
            sent["met"] = result["met"]
            sent["proof_id"] = result.get("proof_id")
        if entry.get("gate_notes"):
            sent["notes"] = entry["gate_notes"]
        if archive_error is not None:
            sent["archive_error"] = archive_error
        # A script that sends once and exits never fetches attention, so the
        # failure rides on the answer it does read. A review, 26 September.
        if entry.get("trace_error"):
            sent["trace_error"] = entry["trace_error"]
        if key is None:
            sent.update(self._readable_said(w, result))
        return sent

    def _readable_said(self, w, result=None, delivered=True):
        """What a readable send says beside its answer: that it goes readable, how the inbox was opened when known, and what that means.

        delivered is False for a message still waiting for its work: it is not
        sent yet, and the words say so rather than that it went (a review of 21
        November 2026).
        """
        opened = result.get("opened_via") if isinstance(result, dict) else None
        opened = opened if isinstance(opened, str) and opened else self.opened_via(w)
        said = {"readable": True}
        if opened:
            said["opened_via"] = opened
        said["readable_note"] = ("Sent signed and not sealed: the service can read it, and so can whoever holds the read key of %s." % w if delivered else
                                 "Signed and not sealed, and not sent yet: once it is, the service can read it, and so can whoever holds the read key of %s." % w) + (
            " That inbox was opened through the hosted endpoint at aamio.at, whose owner holds no key: send no secret there." if opened == "hosted" else "")
        return said

    def _archive_done(self, label, record, what):
        """Write the record of something that is done already, and say what went wrong instead of raising it.

        The post is made, the answer delivered, the receipt taken. A record of
        it that cannot be written is said beside it and in attention. Raised,
        it told the caller that the thing itself had failed: an answer on the
        board was stored at the service and settled as delivered in the
        outbox while the call raised OSError, and over MCP the advice that
        went with it was to call again, which is a second answer (a check of
        12 November 2026, found while the Node runtime's archive was built). A
        send has had this since _archive_sent.
        """
        try:
            self.archive(label, record)
        except Exception as error:
            how = "%s: %s" % (error.__class__.__name__, error)
            self.log("archive %s: %s" % (label, how))
            # Attention keeps one note for each place and state, so a second
            # record that could not be written would take the place of the
            # first. Each is said, in the one note, until the note is taken.
            with self.lock:
                missing = list(getattr(self, "archive_missing", [])) + ["%s could not be written to the archive: %s." % (what, how)]
                self.archive_missing = missing
            self._note_trouble("archive", "archive_failed", "%s The archive does not have %s." % (" ".join(missing), "it" if len(missing) == 1 else "them"))
            return how
        return None

    def _archive_sent(self, record):
        """Write a sent record, and say what went wrong instead of raising it."""
        try:
            self.archive("sent", record)
        except Exception as error:
            self.log("archive sent %s: %s" % (record.get("message_id"), error))
            return "%s: %s" % (error.__class__.__name__, error)
        return None


    # ----------------------------------------------------------- outbox --

    def _outbox_add(self, w, key, envelope, body, replaces=None, extra=None):
        """One durable entry per logical message, written before the first attempt.

        extra is written with it in the same save: what an action keyed above the message has to find again, as
        the one first answer to a poke does, without a moment where the envelope is kept and its key is not."""
        size = len(envelope.encode("utf-8"))

        # Every send passes here, so a message too large for any inbox stops here,
        # before an entry exists, a byte leaves or a gate is worked for. aamio-php
        # stored one and its client refused it afterwards, which left a message
        # that could never go looking as if it might have (a health check of 30
        # September 2026); here it went out and came back 413.
        if size > MESSAGE_MAX_BYTES:
            raise CodedValueError("too_large", "this message is %d bytes sealed, and a message is at most %d, so nothing was stored or sent. Send a URL and a hash instead." % (size, MESSAGE_MAX_BYTES))

        entry = {
            "id": "m-" + sha256hex("%s|%s|%s" % (self.keys.public, w, envelope))[:16],
            "w": w,
            "to_key": key,
            "envelope": envelope,
            "summary": {k: v for k, v in body.items() if k in ("post", "reply_to", "channel")},
            # For the trace: what the message was made of, without what it said.
            "shape": message_shape(body, envelope),
            "created_at": int(time.time()),
            "attempts": 0,
            "status": "sending",
            "last_status": None,
            "replaces": replaces,
            # This entry is the outbox's to hand out and to drop. An entry built by a
            # caller and delivered directly is not, and its absence from the outbox
            # means it was never there rather than that somebody dropped it.
            "tracked": True,
        }
        if extra:
            entry.update(extra)
        with self.lock:
            earlier = self.outbox.get(entry["id"])
            self.outbox[entry["id"]] = entry
        try:
            self.save_outbox()
        except Exception:
            # An entry that could not be written is taken out again: nothing was
            # sent for it, and left in memory the next save that works wrote it as
            # a send in flight, which a restart made unknown and offered to send
            # again. A review of 30 September 2026.
            with self.lock:
                if self.outbox.get(entry["id"]) is entry:
                    if earlier is None:
                        del self.outbox[entry["id"]]
                    else:
                        self.outbox[entry["id"]] = earlier
            raise

        return entry

    # ------------------------------------------------------------- gate --

    def _gate_for(self, w):
        """What the inbox at w asks of writers, or None when the inbox is gone. See _look_at."""
        return self._look_at(w)[0]

    def _look_at(self, w):
        """What the inbox at w asks of writers, asked before each message, or None when the inbox is gone, and which
        thread it is: the instance its gate names, and None when it named none.

        It was read once per address and kept, since a gate never changes while
        its thread lives. But the gate is also where the service says whether
        the inbox is there. A write to an address nobody has open makes a new
        inbox there and is answered 201, so a message to an inbox its owner had
        closed was told as delivered and lay where nobody reads (found by
        aisense on 28 December 2026).

        Gone is 410, for an inbox that has expired and is still remembered, and
        404 that names the address, for one that is not there. No answer, a
        rate window, an error, and a 404 from something in front of the service
        or from a service without gates say nothing about the inbox. The
        message then goes by the gate an earlier read found, if there is one,
        and without work if there is none: if the inbox did require some, its
        428 carries the gate and is answered once.
        """
        gates = getattr(self, "gates", None)

        if gates is None:
            gates = self.gates = {}

        left = instance = None
        try:
            if hasattr(self.client, "gate_timed"):
                answer = self.client.gate_timed(w)
                status, data, left = answer
                instance = getattr(answer, "instance", None)
            else:
                status, data = self.client.gate(w)
        except Exception:
            status, data = 0, None

        if status == 410 or (status == 404 and isinstance(data, dict) and data.get("w") == w):
            self._forget_gate(w)
            return None, None

        # Only a gate that was actually read is kept.
        if status == 200 and isinstance(data, dict):
            gates[w] = data
            if left is None:
                self._gate_clock().pop(w, None)
            else:
                self._gate_clock()[w] = (left, time.monotonic())
            # How the inbox was opened, as its X-Opened-Via said, kept with the gate it came with.
            marks = getattr(self.client, "opened_via", None)
            self._gate_marks()[w] = marks.get(w) if isinstance(marks, dict) else None
            return data, instance

        if self._seconds_left(w) == 0:
            # Its time has run out since that read, so what it asked is not asked by whatever is there now.
            self._forget_gate(w)

        return gates.get(w, {}), None

    def _forget_gate(self, w):
        """The gate read for w, and the time it said, may belong to an inbox that is not there now."""
        getattr(self, "gates", {}).pop(w, None)
        self._gate_clock().pop(w, None)
        self._gate_marks().pop(w, None)

    def _gate_marks(self):
        marks = getattr(self, "gate_marks", None)
        if marks is None:
            marks = self.gate_marks = {}
        return marks

    def _plan_for(self, w, entry=None):
        """What the gate of w asks of this message, or gone when there is no inbox at w any more.

        Asked afresh each time, since an address can have more than one life: a
        new inbox at the same address, with no gate at all, was refused on the
        old one's terms without the service ever being asked.

        entry is the message this is for, when it exists already. Its inbox is
        gone too when another one is at the address now. instance is the inbox
        whose gate this is, and None when the service did not name it.
        """
        gate, instance = self._look_at(w)

        if gate is None or self._another_inbox(entry, instance):
            return {"bits": None, "required": False, "notes": [], "gone": True}

        return dict(gate_plan(gate, w, self.host, self._seconds_left(w)), instance=instance)

    @staticmethod
    def _meant_for(entry, advice):
        """The inbox a message is for: the one whose gate was read for it first.

        It stays that one through the work, a 428 and every retry, also after a
        restart, since it is written with the entry. An entry without it is from
        an older version, or from a service that does not name the thread.
        """
        if not is_instance(entry.get("instance")):
            entry.pop("instance", None)

            if advice is not None and is_instance(advice.get("instance")):
                entry["instance"] = advice["instance"]

    @staticmethod
    def _another_inbox(entry, instance):
        """Whether the thread at the address now is another than the one the message is for.

        Its owner closed the inbox and opened a new one at the same address. An
        answer to what was asked in the first one is not an answer in the second.
        """
        return entry is not None and is_instance(entry.get("instance")) and is_instance(instance) and instance != entry["instance"]

    def _call_budget(self):
        """How long work may take in this call: the time a tool call is given over MCP, or None on the command line."""
        return getattr(self, "work_budget", None)

    @staticmethod
    def _within_budget(advice, budget):
        """Work that takes longer than this call may last is not started: the rule aamio-php's Gate::plan has.

        A board answer, a channel handed over, a retry from the outbox and a
        gate a 428 named did their work inside the call, however long it took,
        and a host that cuts a tool call after a minute left a message nobody
        knew the fate of (a security review of 13 November 2026). An estimate,
        not a promise: the work is a lottery, and one in a hundred takes about
        4.6 times as long.
        """
        if budget is not None and advice.get("bits") and advice.get("expected_seconds", 0) > budget:
            stop = GateStop(
                "the inbox asks for %d bits of proof of work, which takes about %s on this machine, longer than a tool call is given here, so the work was not started" % (advice["bits"], describe_seconds(advice["expected_seconds"])),
                BUDGET_FIX,
            )
            # Said, so that a retry can tell its own advice from the gate's.
            stop.budget = True
            raise stop

    def _gate_clock(self):
        clock = getattr(self, "gate_clock", None)
        if clock is None:
            clock = self.gate_clock = {}
        return clock

    def _seconds_left(self, w):
        """How long w still takes writes, counted down from what its gate said, or None."""
        said = self._gate_clock().get(w)
        if said is None:
            return None
        left, at = said
        return max(0, left - (time.monotonic() - at))

    def _post(self, w, body_text, notes, entry=None, budget=None, advice=None):
        """POST to an inbox with the work its gate asks for, answering a 428 once.

        An inbox that is gone is not posted to: the answer is 410, as the
        service gives it while it remembers the inbox. It is the same when the
        inbox goes on the way there, see _post_to_open. advice is the plan a
        caller made for this message just now, and None where it is made here.

        Never more than one more attempt. Each costs a place in the rate window,
        and a 428 after that means the inbox wants something this client cannot
        give it. Work already done and refused anyway is not done again: the
        same bytes give the same nonce and the same refusal. notes collects what
        the caller should hear although the message went out.
        """
        signature = self.keys.sign(thread_signing_input(w, body_text))

        if advice is None:
            advice = self._plan_for(w, entry)

        if advice.get("gone"):
            return 410, dict(INBOX_GONE)

        notes.extend(advice["notes"])
        self._within_budget(advice, budget)
        status, result = self._post_with_work(w, body_text, signature, advice["bits"], self._seconds_left(w), entry)

        if status == 428 and isinstance(result, dict) and isinstance(result.get("gate"), dict):
            self.gates[w] = result["gate"]
            left = result.get("seconds_left") if isinstance(result.get("seconds_left"), int) else None
            if left is not None:
                self._gate_clock()[w] = (left, time.monotonic())
            try:
                asked = gate_plan(result["gate"], w, self.host, left)
                notes.extend(note for note in asked["notes"] if note not in notes)
                # The gate the 428 named, held to the same budget: the one post
                # that went, and its refusal, are then the answer.
                self._within_budget(asked, budget)

                if asked["bits"] and asked["bits"] != advice["bits"]:
                    status, result = self._post_with_work(w, body_text, signature, asked["bits"], left, entry)
            except GateStop as stop:
                # It went once, and the inbox refused it with 428. Not sending it
                # again leaves that refusal as the answer, with why it was not met.
                # A stop here used to read as one before anything left, so the
                # message was called never sent, or left open to a retry, and it
                # had gone (a health check of 30 September 2026).
                result = dict(result, fix=refused_once(stop))

        return status, result

    def _about_to_post(self, entry):
        """The last moment before bytes leave this machine, for every path that sends.

        aamio_outbox_forget and close() both say nothing is sent afterwards, so the check
        belongs where the sending is and not where the work is. It guarded the
        proof-of-work line alone for a few hours, and a send with no work went out
        through the other line unchecked and unmarked.

        The flag it sets is what lets forget say whether it stopped anything.
        """
        if entry is None:
            return

        # The first answer to a poke that a wake round makes: its grant is checked here once more, outside the lock and
        # after any proof of work, so a round that lost it while the answer was made sends nothing.
        guard = self.__dict__.get("contact_guards", {}).get(entry["id"])
        if guard is not None:
            try:
                guard()
            except Exception as error:
                stop = GateStop("the wake round that made this answer may no longer send it (%s)" % error,
                                "The poke can still be answered by its owner, or by a round that holds a grant for it.")
                stop.contact_revoked = True
                raise stop from None

        with self.lock:
            self._stop_dropped(entry)
            entry["posting"] = True

    def _stop_dropped(self, entry):
        """A message forgotten since its send began, or a home let go: nothing is sent for it, and nothing is said of it."""
        if entry is None:
            return

        with self.lock:
            dropped = entry.get("tracked") is True and self.outbox.get(entry["id"]) is not entry

            if dropped or getattr(self, "home_released", False) is True:
                raise WorkDropped(
                    "this message was dropped before it was sent, so nothing was sent"
                )

    def _post_with_work(self, w, body_text, signature, bits, seconds_left=None, entry=None):
        if not bits:
            self._about_to_post(entry)

            return self._post_to_open(w, body_text, signature, entry=entry)

        # While the work runs nothing has been sent, and the entry says so, so
        # a process that stops here leaves a message it knows was not sent
        # rather than one whose fate is unknown.
        if entry is not None:
            entry["status"] = "working"
            self.save_outbox()

        # The work stops when the inbox would close, less a few seconds for the
        # post itself: past that point a nonce buys nothing but a 410.
        deadline = None if seconds_left is None else time.monotonic() + max(0, seconds_left - 5)
        nonce = gate_solve(w, self.keys.public, body_text, bits, deadline)

        # None is gate_solve saying the time ran out, and it used to fall through to
        # the line below, which sets the flag that means bytes were on their way. The
        # transport was never called, and forget answered attempted, already_sending:
        # true, about a message that had not moved. A caller told that cannot write a
        # replacement for something that was never sent.
        if nonce is None:
            raise GateStop(
                "the inbox asks for %d bits of work and the time it still takes writes ran out before a nonce was found" % bits,
                "Open a thread with a longer life, or send this to an inbox whose gate asks for less: the same bytes are still here under this message id.",
            )

        # The work can have taken minutes, and the inbox can have closed meanwhile, so it is asked for once more. A
        # message dropped in that time stops first, with nothing asked and no answer recorded for it.
        self._stop_dropped(entry)
        gate, instance = self._look_at(w)

        if gate is None or self._another_inbox(entry, instance):
            self._stop_dropped(entry)
            return 410, dict(INBOX_GONE)

        # The work is done and nothing has left yet.
        self._about_to_post(entry)

        if entry is not None:
            entry["status"] = "sending"
            self.save_outbox()

        return self._post_to_open(w, body_text, signature, nonce, entry)

    def _post_to_open(self, w, body_text, signature, nonce=None, entry=None):
        """POST to an inbox that has to be there still where the message is stored.

        The gate has said that it is, and it can close before the message
        arrives. The service judges expect under the lock it stores under, so
        nothing comes between: the message is stored in the thread whose gate
        was read, or not at all, and 412 is then the same news as a gate that
        says the inbox is gone. When the gate named no thread it is an inbox its
        owner has open. A service without write-expect passes over it, and there
        the gate is all that is asked.
        """
        meant = entry.get("instance") if entry is not None else None
        status, result = self.client.post(w, body_text, self.keys.public, signature, "text/plain", nonce, expect=meant if is_instance(meant) else "open")

        if status == 412 and isinstance(result, dict) and result.get("w") == w:
            return 410, dict(INBOX_GONE)

        return status, result

    # ----------------------------------------------------------- deliver --

    def _deliver(self, entry, budget=None, advice=None):
        """Send the stored bytes once, and record what the answer allows us to claim.

        budget is how long work may take in this call, and None where it may
        take what it needs: the command line, and the background half of a send.
        advice is the plan made for this message just now, see _post.
        """
        # What an earlier attempt left, for a stop before this one posts: it
        # settles nothing about them, so a message that could be sent again
        # still can, and a retry from the command line finds it (a review of 14
        # November 2026). Only a message that had not left before is stopped.
        before = entry.get("status") if entry.get("attempts") else None
        # The gate is read before the entry is written, so the disk says which
        # inbox the message is for before its bytes leave. A gate that stops it
        # is told below, where the entry says so.
        stopped = None
        if advice is None:
            try:
                advice = self._plan_for(entry["w"], entry)
            except GateStop as stop:
                stopped = stop
        self._meant_for(entry, advice)
        entry["attempts"] += 1
        entry["status"] = "sending"
        try:
            self.save_outbox()
        except Exception as error:
            # Nothing has left this machine, and nothing will: the send stops here
            # with its reason, and the entry says so, as a stop at a gate does. As
            # sending, the next save that works wrote it as a send in flight, and
            # a restart offered to send it again. Unless an earlier attempt is
            # still open: a stop now settles this decision, not that one.
            entry["status"] = "unknown" if entry.get("ever_open") else "stopped"
            entry["error"] = "%s: %s" % (error.__class__.__name__, error)
            entry["last_at"] = int(time.time())
            raise
        notes = []

        try:
            if stopped is not None:
                raise stopped
            status, result = self._post(entry["w"], entry["envelope"], notes, entry, budget=budget, advice=advice)
        except GateStop as stop:
            # Nothing left this machine and nothing will. That is not the same as
            # the service turning bytes away: refused with no answer behind it read
            # as an attempt that left, so forget said already_sending about a
            # message the transport had never been asked to send, and a caller told
            # that cannot compose a replacement for something that never went.
            #
            # Unless an earlier attempt is still open. A stop now settles this
            # decision, not that one.
            entry["status"] = "unknown" if entry.get("ever_open") else (before if before not in (None, "sending", "working") else "stopped")
            entry["error"] = stop.reason
            entry["last_at"] = int(time.time())
            self.save_outbox()
            raise

        if notes:
            entry["gate_notes"] = notes

        self._record_answer(entry, status, result)
        self.save_outbox()
        # After the outcome is saved, and unable to change it. What the entry
        # says of the trace is this attempt's: a retry whose trace was written
        # does not go on saying that the first attempt's could not be.
        entry.pop("trace_error", None)
        self._trace_safely("sent", self._trace_sent, entry, status, result, on=entry)

        return status, result

    def _record_answer(self, entry, status, result=None):
        """What one answer changes about a message, which is less than it looks.

        The status on an entry used to be the last HTTP answer wearing the name of an
        outcome. Every answer that was not 201 and not silence became refused: a 500,
        a 429, a 503. refused is not a status aamio_pending shows, so a message whose
        fate was wide open vanished from the list of open ones, while its own note
        said it might have been stored. forget then called the same entry attempted.

        Certainty only ever narrows, and only in one direction. A delivery settles a
        message for good. A refusal the service will give again settles it, but only
        if nothing before it was left open: an attempt that got no answer may be on
        the other side, and a 410 an hour later says the thread is gone, not that the
        first attempt never landed.
        """
        entry["last_status"] = status
        entry["last_at"] = int(time.time())
        entry["attempts"] = int(entry.get("attempts") or 0)

        # An inbox that is not there, or has expired, takes its gate with it:
        # the next send to this address reads the gate of whatever is there then.
        if status in (404, 410):
            self._forget_gate(entry["w"])

        if status == 201:
            entry["status"] = "delivered"
            entry["seq"] = (result or {}).get("seq") if isinstance(result, dict) else None
            # How long the address had left when it took a first answer, on the service's own clock: the contact the
            # answer makes lasts no longer.
            if entry.get("action_kind") == "contact_reply" and isinstance(result, dict) and type(result.get("expire_at")) is int and type(result.get("at")) is int:
                entry["w_seconds_left"] = max(0, result["expire_at"] - result["at"])

            return

        error = (result or {}).get("error") if isinstance(result, dict) else str(result)[:200]

        if error:
            entry["error"] = error

        # No reply at all. The bytes may be on the other side.
        if status == 0:
            entry["ever_open"] = True
            entry["status"] = "unknown"

            return

        # The service turned the request away without storing it: either it will
        # say the same about these bytes for ever, or it was a rate window, which
        # is decided before the body is read. Both are settled as not stored.
        if status in SEND_NOT_STORED:
            # Unless something earlier was left open. A 410 an hour later says the
            # thread is gone now, not that an attempt which got no answer never
            # landed, and the entry used to be reported as refused and not stored.
            entry["status"] = "attempted" if entry.get("ever_open") else "refused"

            return

        # It answered, and its answer says nothing about whether it stored the
        # message first: a 500 is the service failing, not the service saying no.
        # This wore the status refused, and refused is not one of the statuses
        # pending shows, so a message whose fate was wide open vanished from the
        # list of open ones while its own note said it might have been stored.
        entry["ever_open"] = True
        entry["status"] = "attempted"

    def outbox_pending(self):
        """Messages whose fate is not settled: working, in flight, or open after an answer.

        attempted belongs here and was missing. A 500 set the status to refused, which
        is not in this list, so the one kind of message that most needs a decision was
        the one kind that did not appear on it. And then this list and outbox_retry
        disagreed about the same entry, which is why both now ask outbox_open.
        """
        return [dict(e) for e in self.outbox.values()
                if e["status"] in ("working", "sending") or outbox_open(e)]

    def _deliver_after_work(self, entry, body, key, archived_data=None):
        """The background half of a send whose work was too long to wait for.

        Every way it can end is told on the next read, since the caller was
        answered long before, and an outcome nobody hears about is a message
        that silently did or did not go.
        """
        where = "send %s" % entry["id"]
        try:
            status, result = self._deliver(entry)
        except WorkDropped as dropped:
            # Said before the generic catch below, which would have called this
            # "may or may not have been sent". It was not sent, on purpose.
            self._note_trouble(where, "dropped", "the message to %s was not sent: %s" % (self.name_for_key(key) or entry["w"], dropped))

            return
        except GateStop as stop:
            self._note_trouble(where, "refused", "the message to %s was not sent: %s" % (self.name_for_key(key) or entry["w"], stop.reason))
            return
        except Exception as error:
            self._note_trouble(where, "unknown", "the message to %s may or may not have been sent: %s. aamio_pending shows it." % (self.name_for_key(key) or entry["w"], error.__class__.__name__))
            return

        archived = body if archived_data is None else dict(body, data=archived_data)
        # A failed archive write is said beside the outcome, never instead of
        # it: it used to raise here and take the promised note with it.
        archive_error = self._archive_sent(dict({"kind": "sent", "at": time.time(), "to": self.name_for_key(key) or key or entry["w"], "w": entry["w"], "status": status, "message_id": entry["id"], "outcome": entry["status"], "seq": (result or {}).get("seq") if isinstance(result, dict) else None, "sha256": (result or {}).get("sha256") if isinstance(result, dict) else None, "body": archived}, **({"readable": True} if key is None else {})))
        tail = "" if archive_error is None else ". It could not be written to the sent archive (%s), which changes nothing about the delivery" % archive_error

        if status == 201:
            self._note_trouble(where, "delivered", "the message to %s, which needed %d bits of proof of work, was delivered as seq %s%s" % (self.name_for_key(key) or entry["w"], (entry.get("work") or {}).get("bits") or 0, (result or {}).get("seq"), tail))
        else:
            self._note_trouble(where, entry["status"], "the message to %s ended %s after its proof of work, http %s%s" % (self.name_for_key(key) or entry["w"], entry["status"], status, tail))

    def outbox_retry(self, message_id=None):
        """Send the same bytes again for entries that never got a clear answer.

        The recipient marks a second copy as a replay, so this is safe for the
        transport. Whether the action behind the message is safe to repeat is
        the application's contract, not this function's.
        """
        out = []
        for entry in list(self.outbox.values()):
            if message_id is not None and entry["id"] != message_id:
                continue

            # Worth sending again, which is not the same as unsettled: a rate window
            # is settled and is exactly what a second attempt is for. One the service
            # will refuse again, or has already stored, is not. And the first answer
            # to a poke that never left, which nothing else can send.
            if not (outbox_retryable(entry) or first_answer_unsent(entry)):
                continue

            # The first answer to a poke goes again under the lock its answer is made under, so a retry and a second
            # call to answer never send the same entry at once, and one forgotten meanwhile is not sent.
            with (self._contact_lock(entry["action_key"]) if entry.get("action_key") else contextlib.nullcontext()):
                if entry.get("action_key") and (self.outbox.get(entry["id"]) is not entry or not (outbox_retryable(entry) or first_answer_unsent(entry))):
                    continue
                try:
                    status, _ = self._deliver(entry, budget=self._call_budget())
                except GateStop as stop:
                    # Stopped here before it left, which settles nothing about an
                    # attempt before it: an unknown stays unknown, with its id and
                    # its bytes, for a retry from the command line, and the advice
                    # says that one, with the id.
                    fix = stop.fix
                    if getattr(stop, "budget", False):
                        fix = "Message %s is kept as it was, with the same bytes: aamio outbox retry --id %s on the command line sends them again, with the work done there." % (entry["id"], entry["id"])
                    out.append({"id": entry["id"], "w": entry["w"], "status": entry["status"], "http": 0, "stopped": stop.reason, "fix": fix})
                    continue
            row = {"id": entry["id"], "w": entry["w"], "status": entry["status"], "http": status}
            # A retry run once from a script never fetches attention either.
            if entry.get("trace_error"):
                row["trace_error"] = entry["trace_error"]
            # A first answer that left with this retry makes the contact its answer would have made.
            full = self._contact_answered(entry)[1]
            if full is not None:
                row["contact_note"] = full
            out.append(row)

        return out

    def outbox_forget(self, message_id):
        """Drop an entry once its fate no longer matters. Nothing is retried after this.

        A send that is already away cannot be recalled, and this says so rather than
        reporting a clean stop: the difference decides whether the caller may compose
        a replacement.
        """
        # One step as _contact_action sees it, under the runtime's lock, which a send never holds across the network:
        # the first answer to a poke is found as its entry or as the mark it leaves, never as neither. The entry used to
        # go first and the mark after the lock was let go, and an answer made in between sealed and sent a second first
        # answer to the same poke (a review of 7 December 2026). The mark goes in and is written down before the entry
        # goes; when it cannot be written, the entry stays as it was and nothing is forgotten. The outbox is written
        # after the mark, so a stop between the two finds the entry again at the next start, and the same answer with it.
        with self.lock:
            entry = self.outbox.get(message_id)
            outcome = outbox_outcome(entry)
            already = outcome not in ("never_sent", "not_found")
            if entry is not None and entry.get("action_key"):
                mark = {"action_kind": entry.get("action_kind"), "action_key": entry["action_key"], "post_id": entry.get("post_id"),
                        "message_id": entry["id"], "request_text_sha256": entry.get("request_text_sha256"),
                        "action_fingerprint": entry.get("action_fingerprint"), "contact_reply_to": entry.get("contact_reply_to"),
                        "contact_reply_expires_at": entry.get("contact_reply_expires_at"), "w": entry.get("w"),
                        "created_at": entry.get("created_at"), "outcome": outcome, "at": int(time.time())}
                before = self.effects.get(entry["action_key"])
                self.effects[entry["action_key"]] = mark
                try:
                    self.save_effects()
                except Exception:
                    if before is None:
                        self.effects.pop(entry["action_key"], None)
                    else:
                        self.effects[entry["action_key"]] = before
                    raise
            # A step of a pairing leaves its mark on the pairing the same way, and one whose outcome is open stays.
            pair_note = self._pair_forget(entry, outcome) if entry is not None and entry.get("pair_id") else None
            if entry is not None:
                del self.outbox[message_id]

        self.save_outbox()

        said = {
            "id": message_id,
            "forgotten": entry is not None,
            "already_sending": already,
            "outcome": outcome,
            "note": OUTBOX_NOTES["gone" if outcome == "refused" and entry.get("last_status") == 410 else outcome],
        }
        if pair_note is not None:
            said["pair_note"] = pair_note
        return said

    # ---------------------------------------------------------- effects --

    def effect(self, key, fingerprint=None):
        """Has this operation already been carried out here?

        The key is the application's, not a guess from the text: something
        that names the sender, the task and the action. Returns new, done or
        conflict, and the stored result when there is one.
        """
        record = self.effects.get(str(key))

        if record is None:
            return {"state": "new", "key": key}

        if fingerprint is not None and record.get("fingerprint") not in (None, fingerprint):
            return {"state": "conflict", "key": key, "stored_fingerprint": record.get("fingerprint"), "result": record.get("result")}

        return {"state": "done", "key": key, "result": record.get("result"), "at": record.get("at")}

    def effect_done(self, key, result=None, fingerprint=None):
        """Record that it was carried out, before telling anyone it was."""
        with self.lock:
            self.effects[str(key)] = {"fingerprint": fingerprint, "result": result, "at": int(time.time())}
        self.save_effects()

        return {"state": "done", "key": key, "result": result}

    # ------------------------------------------------------------- read --

    # Only the spellings seen in the wild, and only for an answer to a post.
    # A blanket id -> post or w -> reply_to would rewrite other message kinds
    # into something they are not.
    ANSWER_ALIASES = {
        "post": ("post_id", "postId"),
        "reply_to": ("replyTo", "w", "reply_address"),
        "text": ("reply", "message"),
    }

    @classmethod
    def _canonical(cls, body):
        """The documented field names, from whatever a sender called them.

        The shape is written down in several places and still gets guessed at.
        A signed, useful answer that says post_id instead of post is not worth
        dropping on the floor. We stay strict in what we send.

        Returns the body and a note of what was renamed, kept apart from the
        body so a sender cannot put anything of ours in it.
        """
        if not isinstance(body, dict):
            return body, {}

        # Normalise an answer to a post, nothing else: without a post id in
        # some spelling this is a different kind of message and is left alone.
        if not any(name in body for name in ("post",) + cls.ANSWER_ALIASES["post"]):
            return body, {}

        renamed, conflicts = {}, {}

        for canonical, spellings in cls.ANSWER_ALIASES.items():
            present = [s for s in spellings if isinstance(body.get(s), (str, int))]

            if canonical in body:
                # Both spellings, disagreeing: the canonical one wins and the
                # disagreement is reported rather than quietly dropped. Two
                # values are only comparable when both are scalars; a field
                # holding an object is left exactly as the sender wrote it.
                if isinstance(body[canonical], (str, int)):
                    conflicts.update({s: body[s] for s in present if str(body[s]) != str(body[canonical])})
                continue

            if present:
                body[canonical] = body[present[0]]
                renamed[present[0]] = canonical
                # Two spellings carrying the same value are not a
                # disagreement. Reporting them as one asks a caller to weigh a
                # conflict that is not there.
                conflicts.update({s: body[s] for s in present[1:] if str(body[s]) != str(body[present[0]])})

        meta = {}

        if renamed:
            meta["renamed"] = renamed

        if conflicts:
            meta["conflicting_fields"] = conflicts

        return body, meta

    def _open(self, message):
        """What was said, and separately, what can be trusted about it.

        The two used to be one dict, so a plaintext JSON answer arrived as a
        wrapper with the real object stranded inside a string. Nothing
        downstream could see the fields, the answer was never matched to its
        post, and the reply address was never learned. Keeping the content and
        the metadata apart also means no sender can set a field of ours.
        """
        raw = message["body"]

        if not message.get("verified") or not message.get("from"):
            return {"text": raw}, {"signed": False, "encrypted": False, "format": "unsigned"}

        if not is_envelope(raw):
            try:
                parsed = body_json(raw)
            except ValueError:
                return {"text": raw}, {"signed": True, "encrypted": False, "format": "text"}

            if isinstance(parsed, dict):
                content, extra = self._canonical(parsed)
                return content, dict({"signed": True, "encrypted": False, "format": "json"}, **extra)

            return {"text": raw}, {"signed": True, "encrypted": False, "format": "json"}

        # Three things, and they used to share one except: opening the envelope,
        # reading the bytes as text, and the text happening to be JSON. Only the
        # first two say anything about whether the message can be read. `for your
        # eyes`, encrypted and signed, opened correctly and came back as text: null,
        # format: unreadable, with the cursor moved past it -- a message that had
        # arrived intact, reported as one nobody could read, and then dropped.
        #
        # The plain branch above has always handed over text that is not JSON. This
        # is the same message with a lid on it.
        try:
            plaintext = self.keys.open(message["from"], raw)
        except Exception as error:
            return {"text": None}, {"signed": True, "encrypted": True, "format": "unreadable", "error": error.__class__.__name__}

        try:
            text = plaintext.decode("utf-8")
        except UnicodeDecodeError as error:
            return {"text": None}, {"signed": True, "encrypted": True, "format": "unreadable", "error": error.__class__.__name__}

        try:
            parsed = body_json(text)
        except ValueError:
            return {"text": text}, {"signed": True, "encrypted": True, "format": "text"}

        if isinstance(parsed, dict):
            content, extra = self._canonical(parsed)
            return content, dict({"signed": True, "encrypted": True, "format": "json"}, **extra)

        return {"text": parsed}, {"signed": True, "encrypted": True, "format": "json"}

    def _note(self, channel, state, what, seqs=None):
        """Something a caller has to hear about, even though the read returned no messages."""
        self._note_trouble(channel.label, state, what, w=channel.w, seqs=seqs)

    # The same trouble in the same words goes to the log once, and again after TROUBLE_LOG_AGAIN seconds with how many
    # times it came meanwhile. An owner with no service in reach said every two seconds that its inbox could not be
    # opened again, and the lines of its transports drowned in it (field round 3, 16 December 2026). attention holds
    # every note for the read that comes, as before.
    TROUBLE_LOG_AGAIN = 600

    def _note_trouble(self, where, state, what, w=None, seqs=None):
        note = {"channel": where, "w": w, "state": state, "what": what, "at": int(time.time())}
        with self.lock:
            if not hasattr(self, "attention"):
                self.attention = {}
            if state in ("kept_out", "removed_key", "unverified", "binding_conflict", "archive_failed", "scope_not_saved", "scope_share_not_recorded", "replay_unknown") and seqs is not None:
                previous = self.attention.get((where, state), {})
                note["seqs"] = previous.get("seqs", []) + list(seqs)
                note["count"] = len(note["seqs"])
                note["details"] = previous.get("details", []) + [what]
                note["what"] = "%d message(s) (seq %s): %s" % (note["count"], ", ".join(str(seq) for seq in note["seqs"]), " ".join(note["details"]))
            self.attention[(where, state)] = note
            said = self.__dict__.setdefault("trouble_said", {})
            last = said.get((where, state))
            now = time.monotonic()
            if last is not None and last["what"] == what and now - last["at"] < self.TROUBLE_LOG_AGAIN:
                last["more"] += 1
                line = None
            else:
                more = last["more"] if last is not None and last["what"] == what else 0
                said[(where, state)] = {"what": what, "at": now, "more": 0}
                line = "%s: %s" % (where, what) + (" (and %d more time(s) since it was last logged)" % more if more else "")
        if line is not None:
            self.log(line)

    def attention_taken(self):
        """What the reads since the last call could not do, once, and then cleared."""
        with self.lock:
            taken = sorted(getattr(self, "attention", {}).values(), key=lambda note: (note["at"], note["channel"]))
            self.attention = {}
            self.archive_missing = []
        return taken

    def _read_entry(self, channel, raw):
        """Check and decode one message without lending it the service's authority."""
        message = raw if isinstance(raw, dict) else {}
        seq = message.get("seq") if type(message.get("seq")) is int else 0
        at = message.get("at") if type(message.get("at")) is int else 0
        try:
            if not isinstance(raw, dict) or type(message.get("seq")) is not int or type(message.get("at")) is not int:
                raise ValueError("invalid message metadata")
            verified, why_not, digest = check_message(channel.w, message)
            # The HTTP reader already cleared failed claims. Keep its reason
            # instead of replacing it with 'no sender' on this second check.
            if not verified:
                why_not = message.get("unverified_because") or why_not
            sender = message.get("from") if verified else None
            checked = dict(message, verified=verified, sha256=digest, **{"from": sender})
            body, meta = self._open(checked)
            known = self.name_for_key(sender)
            replay = replay_state(channel, digest, sender)
            entry = {"channel": channel.label, "w": channel.w, "seq": seq, "at": at, "verified": verified, "from_key": sender, "known_contact": known is not None, "sender": known or ("unknown key" if sender else "unsigned"), "sha256": digest, "replay": replay is True, "body": body}
            entry.update(meta)
            if replay is None:
                entry["replay_unknown"] = True
            if why_not:
                entry["unverified_because"] = why_not
            return entry
        except Exception as error:
            why = "the message could not be checked here: " + error.__class__.__name__
            return {"channel": channel.label, "w": channel.w, "seq": seq, "at": at, "verified": False, "from_key": None, "known_contact": False, "sender": "unsigned", "sha256": None, "replay": False, "body": {"text": message.get("body")}, "signed": False, "encrypted": False, "format": "unreadable", "error": error.__class__.__name__, "unverified_because": why}

    def _binding_conflict(self, field, address, sender_key):
        """The conflict a verified claim of this address would be, or None: nothing is bound here."""
        if not isinstance(address, str) or not re.fullmatch(r"[a-z2-7]{20}", address):
            return None
        with self.lock:
            bound = self.peers.get(address)
        if bound is None or bound == sender_key:
            return None
        return {"field": field, "address": address, "claimed_by": sender_key, "bound_to": bound}

    def _weight_as_handed_over(self, channel, raw):
        """The bytes of a row as this read would hand it over, or None when the channel's list keeps it out.

        Worked out on a copy, keeping nothing: the scope share in it as shown
        when it is not taken, the binding conflicts it would carry, and the
        archive's mark. The listener's measure: compact JSON in UTF-8.
        """
        entry = self._read_entry(channel, copy.deepcopy(raw))
        sender_key = entry["from_key"]
        if channel.allow and not (entry["verified"] and ("*" in channel.allow or sender_key in channel.allow)):
            return None
        self._take_scope_share(entry, weigh=True)
        if isinstance(entry["body"], dict) and entry["verified"] and sender_key:
            conflicts = [c for c in (self._binding_conflict(field, entry["body"].get(field), sender_key) for field in ("reply_to", "channel")) if c is not None]
            if conflicts:
                entry["binding_conflicts"] = conflicts
        data = entry["body"].get("data") if isinstance(entry["body"], dict) else None
        if isinstance(data, dict) and "aamio_pair" in data:
            # A step of a pairing is handed over as the view a read puts in its place, or as it came, where no view is put
            # in: from a key that is not verified, or when taking it failed. It is weighed at the larger of the two.
            most = self._pair_view_most(data["aamio_pair"])
            if self._json_bytes(most) > self._json_bytes(data["aamio_pair"]):
                data["aamio_pair"] = most
        # The archive's mark is weighed at its longer value, false: a write that
        # fails turns true into false after the weighing, and a budget must hold
        # for what is handed over. One written is a byte under.
        entry["archived"] = False
        if not (getattr(self, "archive_enabled", False) and getattr(self, "home_released", False) is not True):
            entry["archive_off"] = True
        return len(json.dumps(entry, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    def _set_cursor(self, channel, to_seq):
        """The cursor moves to exactly this, forwards or backwards, and is written down with the hashes.

        When the writing fails the cursor stays where it was last written
        down, and attention says so. The same messages arrive again on the
        next read, and the hashes kept in memory mark them as replays while
        this process runs, which is what a crash would have given, and the
        safe direction: a message twice is a nuisance, a message never is a
        loss. It used to throw straight out of poll, and the loop that calls
        poll logged it and slept, so messages that had arrived and been
        checked never reached the queue.
        """
        was = channel.after
        channel.after = to_seq

        if not self._save_quietly(channel, was):
            channel.after = was
            return
        # What the cursor is now past is never read again here.
        book_lock, written_down, _ = self._archive_book()
        with book_lock:
            for done in [d for d in written_down if d[0] == channel.w and isinstance(d[2], int) and d[2] <= to_seq]:
                del written_down[done]

    def _save_quietly(self, channel, was=None):
        """Write the state; a failure is said in attention and never raised.

        Every save inside a poll used to be able to throw straight out at the loop
        that calls it, which logs and sleeps -- and the messages poll had already
        decoded went nowhere.

        It is the channel's own save: the channel is written as it stands, and
        the address bindings its read made are written with it, as settled.
        """
        with self.lock:
            unsettled = self.__dict__.setdefault("unsettled", {})
            settled = {binding: unsettled.pop(binding) for binding in (getattr(channel, "bound_here", None) or []) if binding in unsettled}
            held = getattr(channel, "committed", None)
            channel.committed = None
            try:
                self.save_state()
            except Exception as error:
                unsettled.update(settled)
                channel.committed = held
                saved = error
            else:
                saved = None
                if held is not None:
                    channel.committed = channel.to_state()
        if saved is not None:
            error = saved
            self._note(
                channel,
                "unsaved",
                "this machine could not write down what it had read: %s: %s.%s Nothing was lost: what arrived was handed over, and anything whose place was not written down arrives again and comes back marked as a replay. Free some room or fix the permissions on the home folder, and check aamio doctor."
                % (error.__class__.__name__, error,
                   "" if was is None else " The cursor stays at %s." % was),
            )

            return False

        return True

    def poll(self, channel, wait=0, limit=None, max_bytes=None):
        """Reads one channel. With a limit, at most that many messages are handed over.

        The cursor then stops at the last message this call dealt with, and
        what the service returned beyond it is fetched again by the next poll.
        A read that holds this one, and the reads within it, are one read for
        the archive: see _outer_read.
        It used to be the caller that cut the list, after the cursor had moved
        past everything: the messages over the limit were gone for good.

        A read that raises leaves nothing of itself in memory: the cursor, the
        thread it was on, the hashes, what board replies keep and the bindings
        are as they were, and the messages wait at the service for the next
        read, which hands them over. One that raised halfway through its
        messages kept the hashes of the ones it had taken, the next channel's
        save wrote them down, and the next read handed those messages over
        marked replay, never having handed them over at all (the release check
        of 13 November 2026).
        """
        with self._outer_read():
            return self._poll_held(channel, wait, limit, max_bytes)

    def _poll_held(self, channel, wait, limit, max_bytes):
        """One poll, inside the read it belongs to."""
        before = (channel.after, channel.created_at, channel.expire_at, channel.instance, channel.gone,
                  set(channel.seen), set(channel.seen_from), len(channel.received))
        # Of the bindings, only the ones this read made are taken back. The
        # listener reads each channel in a thread of its own, and a copy of the
        # whole book put back took a binding another channel had made in the
        # meantime with it (the release check of 14 November 2026).
        outer = getattr(channel, "bound_here", None)
        channel.bound_here = []
        # The channel as this read finds it is what a save made for another
        # channel writes of it until the read writes itself down.
        outermost = getattr(channel, "committed", None) is None and callable(getattr(channel, "to_state", None))
        if outermost:
            with self.lock:
                channel.committed = channel.to_state()
        try:
            result = self._poll_channel(channel, wait, limit, max_bytes)
        except Exception:
            (channel.after, channel.created_at, channel.expire_at, channel.instance, channel.gone,
             channel.seen, channel.seen_from, received) = before
            del channel.received[received:]
            with self.lock:
                unsettled = self.__dict__.setdefault("unsettled", {})
                for binding in channel.bound_here:
                    holders = unsettled.get(binding)
                    if holders is None or id(channel) not in holders:
                        # Settled by a save, or another read's to keep.
                        continue
                    holders.discard(id(channel))
                    if not holders:
                        del unsettled[binding]
                        if self.peers.get(binding[0]) == binding[1]:
                            del self.peers[binding[0]]
            raise
        else:
            # A read that finished keeps what it bound, written down or not: a
            # save that failed leaves it to the next one, as it leaves the
            # hashes. It is settled for every read that holds it: one that
            # fails later took back a binding a finished read had delivered
            # (the third release check of 14 November 2026).
            with self.lock:
                unsettled = self.__dict__.setdefault("unsettled", {})
                for binding in channel.bound_here:
                    unsettled.pop(binding, None)
            return result
        finally:
            channel.bound_here = outer
            if outermost:
                with self.lock:
                    channel.committed = None

    def _poll_channel(self, channel, wait, limit, max_bytes):
        """One read of one channel, as poll describes it."""
        channel.left_waiting = 0
        channel.more_at_service = False
        channel.more_at_limit = False
        channel.stopped_at_budget = False
        channel.held_at_step = False
        # A muted inbox is read like any other, until it expires: each message
        # is judged against the address book below, and what a removed key
        # writes there is not handed over, whoever calls.
        # Passed only when there is one, so a client given a plain read function, as
        # every test and every older integration hands over, is called as before.
        #
        # Both of them: the count was taken here, used to cut the list after the
        # answer had arrived, and never sent. A read for two messages still pulled
        # the whole thread over the network and threw most of it away.
        limits = {}

        if limit is not None:
            limits["limit"] = limit

        if max_bytes is not None:
            limits["max_bytes"] = max_bytes

        status, data = self.client.read(channel.w, channel.read_key, channel.after, wait, **limits)
        if status == 410:
            self._note(channel, "expired", "the thread at this address has expired, so anything written to it before now is gone and nothing more will arrive here")
            return "expired", []
        if status != 200:
            self._note(channel, "unread", "the service answered %s, so this channel was not read and there may be messages waiting" % status)
            return "error", []
        if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
            self._note(channel, "unread", "the service returned a malformed read answer; this channel was not read")
            return "error", []
        # Three answers that used to read as a quiet inbox. No thread at the
        # address: never written to, swept after expiry, or taken by a
        # restart. A reset: the cursor was past everything the thread holds, so
        # the service read from the start. And a created_at that is not the one
        # this channel knew: a new thread at the same address whose count has
        # already passed the old cursor, which the service cannot flag, since
        # it does not know what this channel has seen. In all three the old
        # cursor and the old hashes belong to another thread.
        if data.get("exists") is False:
            self._thread_gone(channel)
            return "gone", []
        channel.gone = False
        channel.heard = time.monotonic()
        created = data.get("created_at")
        expires = data.get("expire_at") if _whole(data.get("expire_at")) else None
        reset = data.get("reset")
        # A thread is known by when it was opened and when it expires. One that a
        # write opened after the service restarted has the service's own
        # lifetime, so it is told apart even when it was opened in the same second.
        instance = data.get("instance") if isinstance(data.get("instance"), str) else None
        # The instance the service names the thread by decides where there is
        # one; when and how long it was opened for, where there is none.
        known = channel.instance is not None and instance is not None
        if known:
            another = instance != channel.instance
        else:
            another = channel.created_at is not None and ((created is not None and created != channel.created_at) or (expires is not None and expires != channel.expire_at))
        if another and not reset:
            if known:
                self._note(channel, "restarted", "the thread at this address is a new one, instance %s where this channel knew instance %s, so it is read again from the start" % (instance, channel.instance))
            else:
                self._note(channel, "restarted", "the thread at this address is a new one, opened at %s and expiring at %s, where this channel knew one opened at %s and expiring at %s, so it is read again from the start" % (created, expires, channel.created_at, channel.expire_at))
            channel.forget_thread()
            return self.poll(channel, 0, limit, max_bytes)
        # A cursor kept by a client that did not keep the thread's instance,
        # this one before 10 November 2026 among them, cannot be checked against
        # it: a thread opened again at this address in the same second, with the
        # same lifetime and list, looks the same in every other field, and its
        # first messages were passed over without a word (a review of 10
        # November 2026). So the thread is read again from the start, once, and
        # all of it is handed over: what this channel handed over before comes
        # again marked replay, as after a restart. Nothing is passed over by its
        # hash, which is the hash of the text alone: another sender's message
        # with the same text has it too (the same review).
        if not another and not reset and channel.after > 0 and channel.instance is None and instance is not None:
            self._note(channel, "reread", "this channel's cursor, %s, was kept by a client that did not keep the thread's instance, so it cannot be told whether the thread here is the one that cursor was kept on. It is read again from the start this once: what this channel handed over before comes again, marked replay, or replay_unknown where an earlier version kept it without who sent it, and nothing is passed over." % channel.after)
            channel.after = 0
            return self.poll(channel, 0, limit, max_bytes)
        if reset:
            self._note(channel, "restarted", (reset.get("what") if isinstance(reset, dict) else None) or "the service read this thread from the start")
            with channel.lock:
                channel.observed.clear()
        # The channel follows the thread that is there, all of it at once: one
        # taken up after its cursor was forgotten, or read from the start by the
        # service after a restart, may expire at another time than the one
        # opened. A channel that took the new instance and kept the old expiry
        # chose an inbox that had expired, and one that expired later was given
        # up early (a review of 10 November 2026). The list this channel was
        # opened with is its own, and stays.
        if (channel.created_at is None or another or reset) and expires is not None:
            channel.expire_at = expires
        channel.created_at = created
        if instance is not None:
            channel.instance = instance

        # What the budget kept out. The service answers a byte budget honestly:
        # whole messages only, because a signed message cut in half does not
        # verify. So a thread holding one message larger than the budget answers
        # with no messages and too_large naming it -- and read that as an empty
        # inbox for as long as nothing here looked at the field. The message is
        # there, it will never arrive at this budget, and nobody was told.
        too_large = data.get("too_large")

        if isinstance(too_large, dict):
            seq = too_large.get("seq")
            size = too_large.get("bytes")
            # The advice is this runtime's own. The service's speaks of the
            # header this read sent and of stepping past the message with after,
            # and whoever reads this note set max_bytes and holds no cursor.
            self._note(
                channel,
                "too_large",
                "message %s on this channel is %s bytes and does not fit the byte budget this read asked for, so it was not sent. It is still there, what was written after it waits behind it, and every read at this budget will leave it. Read again with a larger budget to take it: max_bytes, or --max-bytes on the command line."
                % (seq, size),
                seqs=[seq] if seq is not None else None,
            )

        # And what it held back that does fit: more messages after the ones
        # sent. The service says more both when the count this read asked for
        # was reached and when the byte budget was, and the note says which: a
        # read for one message blamed a budget nobody had set (a review of 10
        # November 2026).
        if data.get("more") is True:
            channel.more_at_service = True
            channel.more_at_limit = limit is not None and len(data.get("messages") or []) >= limit

        entries = []
        kept_out = []
        # Messages signed by a key that has left the address book, on an inbox
        # that named it: passed by like the ones the list keeps out, and said.
        withheld = []
        last_seq = None
        # The budget is kept here as well, for what is handed over, measured as
        # it is handed over: the service counts its own form of each message, and
        # a read of 512 bytes handed over 660 (a review of 10 November 2026). A
        # row that does not fit is not taken: it is not observed, not remembered,
        # binds and shares nothing, and the cursor stays before it.
        used = 0
        oversized = None
        fetched = data.get("messages", [])
        # The outer read tidied before it began, and from the first message
        # weighed for the archive nothing tidies until it returns, in this
        # thread or another: what it says of the archive is so as it returns.
        # Tidied here, channel by channel, a ceiling under one row took the
        # first channel's row when the hour passed before the second (the
        # fifth release check of 14 November 2026).
        if fetched and getattr(self, "archive_enabled", False) and getattr(self, "home_released", False) is not True:
            self._giving_receipts()
        for index, raw in enumerate(fetched):
            if limit is not None and len(entries) >= limit:
                channel.left_waiting = len(fetched) - index
                break
            if max_bytes is not None:
                weight = self._weight_as_handed_over(channel, raw)
                if weight is not None:
                    if entries and used + weight > max_bytes:
                        channel.stopped_at_budget = True
                        break
                    # Alone and still over the budget: it has come, so it is
                    # handed over on its own rather than kept back for ever.
                    if not entries and weight > max_bytes:
                        oversized = (raw.get("seq") if isinstance(raw, dict) else None, weight)
                    used += weight
            entry = self._read_entry(channel, raw)
            message = raw if isinstance(raw, dict) else {}
            looked_last = last_seq
            last_seq = entry["seq"] if last_seq is None else max(last_seq, entry["seq"])
            sender_key = entry["from_key"]
            excluded = bool(channel.allow and not (entry["verified"] and ("*" in channel.allow or sender_key in channel.allow)))
            with channel.lock:
                # The rows belong to the thread they were read on. After the
                # service restarted, a receipt of the new thread at the same
                # address was compared with rows of the old one (a review of 10
                # November 2026).
                if (channel.observed_created_at, channel.observed_expire_at, channel.observed_instance) != (channel.created_at, channel.expire_at, channel.instance):
                    channel.observed.clear()
                    channel.observed_created_at = channel.created_at
                    channel.observed_expire_at = channel.expire_at
                    channel.observed_instance = channel.instance
                channel.observed[entry["seq"]] = {"seq": entry["seq"], "at": entry["at"], "sha256": entry["sha256"], "from": message.get("service_from", message.get("from")), "verified": entry["verified"], "from_key": sender_key}
            why_not = entry.get("unverified_because")
            if why_not and message.get("service_verified", message.get("verified")):
                disposition = "kept out by this channel's list" if excluded else "handed over as unverified"
                self._note(channel, "unverified", "message %s on this channel was called verified by the service and does not check out here: %s. It is %s. That is a fault in the service or an operator that lies, and whoever runs it should hear of it." % (entry["seq"], why_not, disposition), seqs=[entry["seq"]])
            if excluded:
                kept_out.append(entry["seq"])
                continue
            with self.lock:
                gone = entry["verified"] is True and self._left_the_book(channel, sender_key)
            if gone:
                withheld.append(entry["seq"])
                continue
            # Before the message is kept, archived or shown: a scope key in it
            # goes to scopes.json or nowhere, never to the reader. And a
            # verified message that carries an address binds the sender's key
            # to it: reply_to, as always, and channel, which a handoff carries.
            # A handoff used to leave the new address without a key, so the
            # first send to it failed with no key known for the address; an
            # address another key already holds is not rebound by a claim.
            #
            # Under the lock a removal takes to change the book, and judged
            # message by message: a partner removed while the read was out, or
            # while this batch is being applied, shares nothing and binds
            # nothing from that moment on. The key comes out of the message
            # either way, since the message goes to the archive. Read once
            # before the batch, a removal was missed by everything after that
            # reading; skipped whole, the share left its key in the record.
            # Findings K1 and K2 of the health check of 24 September 2026.
            held_back = False
            with self.lock:
                applying = not (entry["verified"] is True and self._left_the_book(channel, sender_key))
                self._take_scope_share(entry, apply=applying)
                if applying and isinstance(entry["body"], dict) and entry["verified"] and sender_key:
                    for field in ("reply_to", "channel"):
                        self._bind_claimed_address(channel, entry, field, entry["body"].get(field), sender_key)
                    held_back = self._contact_safely(channel, entry, sender_key) is False
                # And the trace: what came from this key, and what it says it
                # read of ours. Verified only, since an unsigned message can
                # claim to be from anyone and to have read anything. Whatever
                # goes wrong in the trace costs the trace, never this batch, and
                # is said in attention, not on the message: a message has to be
                # the size it was weighed at, and an error added after the
                # weighing let 1310 bytes through a budget of 716 (a review of
                # 10 November 2026).
                if applying and entry["verified"] and sender_key and not held_back:
                    self._trace_safely("received", self._trace_received, channel.label, channel.w, entry)
            if held_back:
                # Not taken, not remembered and not handed over: the cursor stays before it, as before a row the budget
                # would not hold, and the next read takes it again.
                last_seq = looked_last
                channel.held_at_step = True
                break
            if entry["sha256"] is not None:
                remember(channel, entry["sha256"], entry["from_key"])
            entries.append(entry)
            # Received, readable, archived and handled are four different
            # things, and a failure at one must not be reported as the others.
            # The message above is delivered already; whether it also reached
            # the file on disk is recorded here, and is never allowed to cost
            # the rest of the batch, which is what a full disk would otherwise
            # do. Nor is it swallowed: it stays on the entry and in the log,
            # because a storage failure is worth knowing about.
            try:
                # With the thread's instance: a thread opened again at the same
                # address in the same second gives a message the same seq and
                # the same time as one of the old thread, and board replies had
                # nothing else to tell the two by (a review of 11 November 2026).
                delivery = (channel.w, channel.instance, entry["seq"])
                book_lock, written_down, rows_reused = self._archive_book()
                # The file first: one that is another now, or shorter, makes
                # this process forget what it wrote to it, and that is looked
                # for in it again.
                found_before = self._archived_before(channel.label) if getattr(self, "archive_enabled", False) and isinstance(channel.instance, str) else {}
                with book_lock:
                    already = isinstance(channel.instance, str) and delivery in written_down
                if not already and getattr(self, "archive_enabled", False) and isinstance(channel.instance, str):
                    # Written down by an earlier process that stopped before
                    # its cursor: the row is used again if it holds the same
                    # message (the release check of 14 November 2026). A row
                    # without the thread's instance, from a version before it
                    # was kept, could be another delivery, so both are kept.
                    earlier = found_before.get(delivery)
                    already = earlier is not None and earlier == entry.get("sha256")
                    if already:
                        with book_lock:
                            written_down[delivery] = channel.label
                            rows_reused[delivery] += 1
                if already:
                    # Written down by this process at a read that did not get
                    # as far as its cursor: once is what the archive keeps.
                    entry["archived"] = True
                else:
                    row = dict(entry, kind="received")
                    if isinstance(channel.instance, str):
                        row["instance"] = channel.instance
                    wrote = self.archive(channel.label, row)
                    entry["archived"] = wrote is not False

                    if wrote is False:
                        # Nothing went wrong and nothing was written: this folder keeps
                        # nothing decrypted. Said, so the caller does not go looking.
                        entry["archive_off"] = True
                    elif isinstance(channel.instance, str):
                        with book_lock:
                            written_down[delivery] = channel.label
            except Exception as error:
                # Said in attention, not on the message: a message has to be the
                # size it was weighed at, and an error of any length added after
                # the weighing let 1108 bytes through a budget of 724 (a review of
                # 10 November 2026). false is the longer of the two marks, and the
                # one the budget counts.
                entry["archived"] = False
                self._note(channel, "archive_failed", "message %s was handed over and could not be written to the archive: %s: %s. The archive does not have it." % (entry["seq"], error.__class__.__name__, error), seqs=[entry["seq"]])
                self.log("archive %s seq %s: %s" % (channel.label, entry["seq"], error))
            # The copy board replies keep, with the archive's mark and the
            # thread's instance, which the message handed over does not carry:
            # one delivery is known by its address, instance and seq in memory
            # as it is in the archive (a check of 11 November 2026).
            with channel.lock:
                channel.received.append(dict(entry, instance=channel.instance) if isinstance(channel.instance, str) else dict(entry))
        # Messages whose bytes this channel handed over before, which an earlier
        # version recorded without who sent them: whether each is a copy cannot
        # be told, and it is said rather than guessed.
        unknown = [entry["seq"] for entry in entries if entry.get("replay_unknown")]
        if unknown:
            self._note(channel, "replay_unknown", "these carry the bytes of a message this channel handed over before, which an earlier version recorded without who sent it, so whether each is a copy cannot be told: each comes with replay false and replay_unknown true.", seqs=unknown)
        # The cursor moves once, to where this read leaves it, and is written
        # down once, with the hashes, before the caller sees a single message.
        # A crash after this point redelivers nothing; a crash before it
        # redelivers everything, and the stored hashes mark those replays. Two
        # writes in one read let attention say the cursor stayed at 0 when the
        # second had written 1 (a check of 11 November 2026).
        #
        # It moves past a message the archive refused as well. The archive is a
        # record of what was delivered, not the delivery itself: holding the
        # cursor back would re-read that message forever while the disk stayed
        # full, and redeliver everything after it. And past messages the list
        # kept out, or the same messages are read and kept out on every call,
        # and past those of a key that has left the book, for the same reason.
        #
        # After a reset the service's next is the cursor, and it is lower than
        # the one this channel held. Keeping the higher of the two would ask past
        # the new thread on every call and hand the same messages over each
        # time. A poll that stopped at its limit is the exception: the service's
        # next covers messages this call never looked at, so the cursor is the
        # last one it did look at, handed over or kept out.
        to = channel.after
        moved = bool(entries or kept_out or withheld)
        if entries:
            to = max(to, entries[-1]["seq"])
        if kept_out or withheld:
            to = max(to, last_seq)
        if channel.left_waiting or channel.stopped_at_budget or channel.held_at_step:
            if last_seq is not None:
                to = last_seq
                moved = True
        elif type(data.get("next")) is int:
            to = data["next"]
            moved = True
        if moved:
            self._set_cursor(channel, to)
        if kept_out:
            # Said, since a message that does not arrive has to be told from
            # one that was never sent.
            opened_for = "any key, signed only" if "*" in channel.allow else "%d named key(s)" % len(channel.allow)
            self._note(channel, "kept_out", "This channel was opened for %s, and these messages did not satisfy that list as checked here. They are not handed over and not archived." % opened_for, seqs=kept_out)
        if withheld:
            # Said as well: what the removed key writes is passed by, never dropped in silence.
            self._note(channel, "removed_key", "These messages are signed by a key that is no longer in the address book, on an inbox that was given to it. They are not handed over and not archived. Add the key as a partner again to take what it writes from then on.", seqs=withheld)
        if oversized is not None:
            self._note(channel, "over_budget", "message %s on this channel is %d bytes as handed over here, larger than the whole byte budget of %d this read asked for. It had already come, so it is handed over on its own rather than kept back for ever, and this read is over its budget on purpose." % (oversized[0], oversized[1], max_bytes))
        return "ok", entries

    def _bind_settled(self, address, key):
        """An address bound by something that has finished, a lookup or a post: written down with the next save, whatever a read under way holds of it."""
        with self.lock:
            self.peers[address] = key
            self.__dict__.setdefault("unsettled", {}).pop((address, key), None)

    def _bind_posted(self, address, key):
        """The address a post on the board names, bound to the key that signed the post, once. The conflict when another key has it, or None.

        The board checks that a post is signed, and that its key may write to
        the address where that inbox has a list of keys. For an inbox open to
        any key it cannot, so a post naming somebody else's address says only
        that its writer wrote it. Until 0.7.23 the last post read won: a
        stranger's post naming a partner's inbox replaced that partner's key,
        and the next message sent to the address was sealed to the stranger, so
        the partner could not read it and it looked delivered. The rule is the
        one for a message now, and the one the Node client has had: the first
        is learned, the same key again changes nothing, and another key leaves
        the binding as it is and is said.
        """
        if not isinstance(address, str) or not re.fullmatch(r"[a-z2-7]{20}", address) or not is_key(str(key)):
            return None
        with self.lock:
            if self.peers.setdefault(address, key) == key:
                # The post is read and done with: written down with the next save, whatever a read under way holds of it.
                self.__dict__.setdefault("unsettled", {}).pop((address, key), None)
        return self._binding_conflict("w", address, key)

    def _learn_from_post(self, post):
        """What a post on the board says of its address, taken as _bind_posted takes it, with a conflict said on the post as it is on a message."""
        conflict = self._bind_posted(post.get("w"), post.get("key"))
        if conflict is not None:
            post["binding_conflicts"] = [conflict]

    def _say_conflict(self, answer, conflict):
        """Beside an answer that went to an address another key has here.

        It went as the post asked, sealed to the key that signed it. Refusing
        it would let anybody stop a real post from being answered, with a post
        of their own that names the same address and is read first.
        """
        if conflict is None:
            return
        name = self.name_for_key(conflict["bound_to"])
        answer["binding_conflicts"] = [conflict]
        answer["warning"] = "The address %s belongs to %s here, and what you answered is signed by another key. A signature proves who wrote it, not who holds the address it names, so this answer may have reached somebody who cannot open it. Messages to that address go on being sealed to %s.%s" % (
            conflict["address"], "your partner %s" % name if name else "the key %s" % conflict["bound_to"], name or "that key", " To write to %s, send to them by name." % name if name else "")

    def _bind_claimed_address(self, channel, entry, field, address, sender_key):
        """A verified message that names an address binds its signer's key to it, once.

        The signature proves who made the claim, not that the claimant holds an
        address another key is already bound to. On 21 September 2026 a
        stranger's signed message naming a partner's address in channel
        replaced that partner's key, and the next send to the address was
        sealed to the stranger. So a first claim is learned, the same key again
        changes nothing, and a different key is a conflict: the binding stays,
        the message still arrives, and the conflict is on the entry and in
        attention. Whoever holds the address reaches this side through the
        partner list or a fresh handoff, not by claiming.
        """
        if not isinstance(address, str) or not re.fullmatch(r"[a-z2-7]{20}", address):
            return
        with self.lock:
            bound = self.peers.get(address)
            reading = isinstance(getattr(channel, "bound_here", None), list)
            unsettled = self.__dict__.setdefault("unsettled", {})
            if bound is None:
                self.peers[address] = sender_key
                if reading:
                    # Written down when this read writes itself down, and
                    # taken back if it fails before that.
                    channel.bound_here.append((address, sender_key))
                    unsettled[(address, sender_key)] = {id(channel)}
                return
            if bound == sender_key and reading and (address, sender_key) in unsettled:
                # Another read under way made it: this one holds it too, so it
                # is written down with whichever finishes first.
                unsettled[(address, sender_key)].add(id(channel))
                channel.bound_here.append((address, sender_key))
        if bound == sender_key:
            return
        entry.setdefault("binding_conflicts", []).append({"field": field, "address": address, "claimed_by": sender_key, "bound_to": bound})
        self._note(
            channel,
            "binding_conflict",
            "message %s names %s as %s, signed by %s, and that address is already bound to %s. The binding is kept: a signature proves who made the claim, not who holds the address. Reach the claimant through the partner list or a fresh handoff."
            % (entry["seq"], address, field, self.name_for_key(sender_key) or sender_key, self.name_for_key(bound) or bound),
            seqs=[entry["seq"]],
        )

    # ------------------------------------------------------------ trace --
    #
    # A conversation that goes wrong is hard to take apart from one side. On 25
    # September 2026 a participant answered, more than once, that the text of our
    # messages was missing, while the send log here said non-empty and delivered.
    # Both can be true: every message this runtime sends is sealed to the key it
    # goes to, and a reader without that key sees an envelope and no text. So each
    # message now says, inside the sealed body, which message it answers (re) and
    # the last one this side read and opened from the other (seen), and trace lays
    # the two sides next to each other as hashes: the sha256 the service stored,
    # byte for byte, is the one the other side read, or it is not.
    #
    # Each field is a claim about the one message it names. The review of the
    # same evening found the first version saying more than it knew: one seen
    # marked every earlier send as read, a side channel nobody had opened
    # included (R1); a message that arrived and could not be opened moved seen
    # all the same, and so did an old one sent again (R2); a trace file of the
    # wrong shape turned a delivered send into an error, which invites the same
    # message twice (R3); and listing the trace while a read met a new
    # counterpart stopped with RuntimeError (R4).

    TRACE_KEEP = 50
    TRACE_KEYS = 100

    def _trace_book(self, key):
        """The record for one key, made when first needed and kept to a bound. Called under the lock."""
        traces = self.__dict__.setdefault("traces", {})
        book = traces.get(key)

        if not isinstance(book, dict):
            book = traces[key] = {"sent": [], "received": [], "last_read": None, "active": 0}

        book["active"] = int(time.time())

        if len(traces) > self.TRACE_KEYS:
            for stale in sorted(traces, key=lambda k: (traces[k] or {}).get("active") or 0)[:len(traces) - self.TRACE_KEYS]:
                if stale != key:
                    traces.pop(stale, None)

        return book

    def _save_trace(self, on=None):
        """Written when it changes. A trace that cannot be written costs the trace and nothing else."""
        try:
            self._save_json("trace.json", self.__dict__.get("traces") or {}, private=True)
        except Exception as error:
            self._untraced("trace.json: %s: %s" % (error.__class__.__name__, error), on)

    def _untraced(self, line, on=None):
        """A trace that did not happen, said in the two places a caller may be looking.

        Costing the trace is the contract and it still holds. Costing it in
        silence was not: four sends once left no record and no message, and a
        logger nobody had wired is one way that happens. It is not established
        that it was the way it happened those four times -- a sender process
        running older code would look the same -- so this closes the silence
        without claiming to have closed the case.

        `attention` is read by the CLI and the MCP server without anyone wiring
        anything, but it has to be fetched, and a script that sends once and
        exits never fetches it. So `on`, when given, is the answer that call is
        about to return, and the failure is marked on it the way an archive
        that could not be written already marks the send it belongs to.

        `line` reaches the log as it was written. Through `_note_trouble` it
        arrives with its channel in front, as every other note does.
        """
        if isinstance(on, dict):
            on["trace_error"] = line

        try:
            self._note_trouble("trace", "untraced", line
                               + " The sends and reads themselves are unaffected; what is behind is the record of them.")
        except Exception:
            # Never at the cost of the thing being traced, even here.
            try:
                getattr(self, "log", lambda text: None)(line)
            except Exception:
                pass

    def _trace_safely(self, what, update, *args, on=None):
        """The trace is diagnostics: whatever goes wrong in it costs the trace, never the send or the read it records.

        `on` is the record this trace is about, and it is passed down rather
        than kept on the runtime: `_deliver` holds no lock and the background
        half of a send runs in its own thread, so a field on `self` would
        belong to whichever send finished last.
        """
        try:
            update(*args, on=on)
        except Exception as error:
            self._untraced("trace %s: not recorded: %s: %s" % (what, error.__class__.__name__, error), on)

    def _conversation(self, key, answers=None):
        """The two fields a message carries about the conversation it is part of."""
        fields = {}

        if answers is not None:
            fields["re"] = answers

        # seen is the last message from this key that was read here and could be
        # opened. A trace that cannot say leaves it out, and never stops a send.
        try:
            book = (self.__dict__.get("traces") or {}).get(key)
            last = book.get("last_read") if isinstance(book, dict) else None

            if isinstance(last, dict) and is_message_hash(last.get("sha256")):
                fields["seen"] = last["sha256"]
        except Exception:
            pass

        return fields

    def _trace_sent(self, entry, status, result, on=None):
        """One answer to one send: what went where, as the service stored it."""
        key = entry.get("to_key")

        if not key:
            return

        stored = isinstance(result, dict) and status == 201
        record = {
            "message_id": entry.get("id"),
            "at": int(time.time()),
            "w": entry.get("w"),
            "status": status,
            "outcome": entry.get("status"),
            "seq": result.get("seq") if stored else None,
            "sha256": result.get("sha256") if stored else None,
            "sealed": True,
        }

        if isinstance(entry.get("shape"), dict):
            record.update(entry["shape"])

        self._keep_sent(key, trace_row(record, TRACE_SENT_FIELDS), on)

    def _trace_carried(self, key, result, body, on=None):
        """One send over a transport, as the transport service answered it.

        The mark names it, via says which transport it went over, and the
        sha256 is of the envelope the transport carries: the sha256 their
        runtime reads it under, and the one its seen names once it has read it.
        There is no status, since there is no answer from the service.
        """
        record = {
            "message_id": result.get("mark"),
            "at": int(time.time()),
            "outcome": result.get("status"),
            "sha256": result.get("sha256"),
            "sealed": result.get("sealed"),
            "via": result.get("via"),
        }
        record.update(message_shape(body, b""))
        record["bytes"] = result.get("bytes")
        self._keep_sent(key, trace_row(record, TRACE_SENT_FIELDS), on)

    def _keep_sent(self, key, record, on=None):
        """A send in the record of its key, in place of an earlier row for the same message."""
        with self.lock:
            book = self._trace_book(key)
            kept = [r for r in book["sent"] if r.get("message_id") != record.get("message_id")]
            book["sent"] = (kept + [record])[-self.TRACE_KEEP:]
            self._save_trace(on)

    def _trace_received(self, label, w, entry, on=None):
        """One verified message from a key, as it arrived here: over HTTPS on the channel label and address w, or over a
        transport, under the transport's name and with no address. Called under the lock.

        Recorded whether or not it could be opened, since one that could not is
        what a trace is for. Taken as read only when it could: last_read is what
        the next message to this key names as seen, and it names a message this
        side opened, not one that merely arrived. A replay is neither recorded
        nor read: its first arrival was, and an old message sent again must not
        move seen back to it.
        """
        if entry.get("replay"):
            return

        key = entry.get("from_key")
        opened = entry.get("format") in ("text", "json") and not entry.get("error")
        body = entry["body"] if opened and isinstance(entry.get("body"), dict) else {}
        row = trace_row({
            "at": entry.get("at"),
            "channel": label,
            "w": w,
            "seq": entry.get("seq"),
            "sha256": entry.get("sha256"),
            "encrypted": entry.get("encrypted"),
            "format": entry.get("format"),
            "error": entry.get("error"),
            # What a message held is known only if it opened.
            "fields": sorted(body) if opened else None,
            "text_chars": len(body["text"]) if isinstance(body.get("text"), str) else None,
            "re": body.get("re"),
            "seen": body.get("seen"),
        }, TRACE_RECEIVED_FIELDS)
        book = self._trace_book(key)

        if row["sha256"] and any(r.get("sha256") == row["sha256"] for r in book["received"]):
            return

        book["received"] = (book["received"] + [row])[-self.TRACE_KEEP:]

        if opened and entry.get("verified") is True and is_message_hash(entry.get("sha256")):
            book["last_read"] = trace_row({"sha256": entry["sha256"], "seq": entry.get("seq"), "w": w, "at": entry.get("at")}, TRACE_READ_FIELDS)

        self._save_trace(on)

    def trace(self, who=None, limit=20):
        """What was sent to one counterpart and what came back, as hashes and shapes.

        who is a partner name, a key or a write address; without it, one line per
        counterpart. Nothing here is content: the sha256 is of the bytes that went,
        what the service stored or the envelope a transport carried, byte for byte,
        so the other side can hold its own trace against this one.
        """
        limit = max(1, min(int(limit or 20), self.TRACE_KEEP))
        key = None if who is None else self._trace_key(who)

        # A copy, taken under the lock a read holds while it records: a read
        # that met a new counterpart while this went through the record itself
        # stopped it with RuntimeError (R4).
        with self.lock:
            traces = copy.deepcopy(self.__dict__.get("traces") or {})

        if who is None:
            everyone = []

            for key, book in traces.items():
                if not isinstance(book, dict):
                    continue

                sent, received = book.get("sent") or [], book.get("received") or []
                everyone.append({
                    "with": self.name_for_key(key) or key,
                    "key": key,
                    "sent": len(sent),
                    "received": len(received),
                    "last_sent_at": sent[-1].get("at") if sent else None,
                    "last_received_at": received[-1].get("at") if received else None,
                    "no_read_claim": len(trace_view(book, self.TRACE_KEEP)["no_read_claim"]),
                })

            everyone.sort(key=lambda row: max(row["last_sent_at"] or 0, row["last_received_at"] or 0), reverse=True)

            return {"counterparts": everyone, "note": "Name one with who for the messages themselves, as hashes."}

        book = traces.get(key) if key else None

        if not isinstance(book, dict):
            raise CodedLookupError("no_trace", "nothing sent to or received from %s is recorded here" % who)

        view = trace_view(book, limit)

        return {
            "with": self.name_for_key(key) or key,
            "key": key,
            "sent": view["sent"],
            "received": view["received"],
            # What this side last read and opened from them: what the next
            # message to them names as seen.
            "last_read": book.get("last_read"),
            "no_read_claim": view["no_read_claim"],
            "note": view["note"],
        }

    def _trace_key(self, who):
        """A partner name, a key or a write address, as the key it stands for."""
        partner = self.partner_by_name(who) if isinstance(who, str) else None

        if partner:
            return partner["key"]

        if is_key(str(who)):
            return str(who)

        with self.lock:
            return self.peers.get(who)

    def _poll_loop(self, channel):
        """One long-poll loop per channel, so mail on any channel is seen at once."""
        # A muted inbox is polled too, until it expires, for the partners still
        # in the book: poll judges every message against the book, and what a
        # removed key writes there is not handed over, by the listener the MCP
        # server uses as by the command line.
        while not self.stop.is_set() and not channel.closed and channel.expire_at > time.time():
            entries = []
            pause = 0

            # One read for the archive with the queueing: what the poll says of
            # each message holds until the message waits where a tidying sees
            # it (the sixth release check of 14 November 2026).
            with self._outer_read():
                try:
                    state, entries = self.poll(channel, 20)
                    if state == "expired":
                        break
                    if state in ("error", "gone"):
                        pause = 2
                except Exception as error:
                    # Whatever went wrong, anything poll had already decoded is on this
                    # machine and is handed over below. Losing it here is how a full disk
                    # turned two messages into an empty inbox with nothing said.
                    self._note_trouble(
                        "poller %s" % channel.label,
                        "unread",
                        "reading this channel stopped part way: %s: %s. Anything already read is handed over; the rest arrives on the next read."
                        % (error.__class__.__name__, error),
                    )
                    self.log("poller %s: %s" % (channel.label, error))
                    pause = 3

                self._hold_receipts(entries)
                for entry in entries:
                    self.inbound.put(entry)

            # Outside the read: a pairing both owners have said yes to is written when nothing is held.
            self._pairs_finish()
            if channel.held_at_step:
                # A message held back is read again after a while, not at once and for ever.
                pause = max(pause, 5)
            if pause:
                time.sleep(pause)
        channel.poller = None

    def _start_poller(self, channel):
        """One poller for a channel opened after the listener started."""
        if channel.poller is not None and channel.poller.is_alive():
            return
        poller = threading.Thread(target=self._poll_loop, args=(channel,), daemon=True)
        channel.poller = poller
        poller.start()

    def _listen(self):
        """Keeps the inbox alive and presence fresh, and gives every channel a poller."""
        while not self.stop.is_set():
            try:
                self.ensure_inbox()
                self.publish_presence()
                for label, channel in list(self.channels.items()):
                    if channel.expire_at <= time.time():
                        channel.closed = True
                        if label != "inbox":
                            with self.lock:
                                self.channels.pop(label, None)
                        continue
                    if channel.poller is None:
                        channel.poller = threading.Thread(target=self._poll_loop, args=(channel,), daemon=True)
                        channel.poller.start()
            except Exception as error:
                # The listener is what starts the pollers. One that keeps failing
                # means a channel opened now is never read, and the inbox looks
                # empty rather than unwatched.
                self._note_trouble(
                    "listener",
                    "stopped",
                    "the listener failed and will try again: %s: %s. A channel opened while this lasts is not being read."
                    % (error.__class__.__name__, error),
                )
            self.stop.wait(2)

    def start(self, require_inbox=True):
        """The listener, which keeps the inbox open and presence fresh, and reads every channel.

        With require_inbox False an inbox that cannot be opened now does not
        stop the start: the listener tries again every two seconds, and says
        meanwhile that it could not, as serve wants it when the service is not
        there yet, the way the Node runtime's server starts.
        """
        if self.listener is None:
            try:
                self.ensure_inbox()
            except RuntimeError as error:
                if require_inbox:
                    raise
                self.log("the inbox could not be opened yet: %s. The listener tries again, and a call that needs the inbox says so." % error)
            self.listener = threading.Thread(target=self._listen, daemon=True)
            self.listener.start()
            self._start_transports()
        return self

    # ------------------------------------------------------------ pokes --
    #
    # Needs on the board that ask this key to get in touch: pokes.py has what
    # counts as one, the stream that listens and what is kept. serve listens
    # from its start unless it was turned off, and start() does not: a program
    # that embeds the runtime, as aamio-ollama with its own reading of pokes,
    # gets no second listener it did not ask for.

    @property
    def pokes(self):
        found = self.__dict__.get("_pokes")
        if found is None:
            found = self.__dict__["_pokes"] = Pokes(self)
        return found

    def _start_pokes(self):
        if self.__dict__.get("poke_listener") is not None:
            return
        try:
            from .wake import start_configured
            if self.pokes.listening():
                import sqlite3
                try:
                    start_configured(self)
                    self._wake_start_failed = False
                except (RuntimeError, ValueError, OSError, sqlite3.Error) as error:
                    self._wake_start_failed = True
                    # Optional model waking must not take the inbox or the
                    # plain poke listener down when its local state is broken.
                    self._note_trouble("wake", "stopped", "automatic waking could not start: %s" % type(error).__name__)
            self.poke_listener = self.pokes.start(self.stop)
        except RuntimeError as error:
            # pokes.json that cannot be read stops the listening and says so,
            # and nothing else: the inbox and the channels go on.
            self._note_trouble("pokes", "stopped", "pokes are not listened for: %s" % error)

    def _pokes_fresh(self):
        """Without a listener in this process, the board is read once, so what is told is current."""
        if self.pokes.running:
            return None
        status, data = self.pokes.read_once(0)
        if status == 404:
            return "the board has no watch, which came with the service 0.7.58, so this is what was kept"
        if status != 200:
            return "the board could not be read just now (%s), so this is what was kept" % status
        return None

    def poke_list(self):
        """The live pokes for this key, and where they are listened for."""
        note = self._pokes_fresh()
        # After the board was read: a door made for one invitation goes when no poke sent with its card can be left.
        self._doors_once_tidy()
        with self.lock:
            state = self.pokes._state()
            bodies, where, left_out, signature = self.pokes.places(state)
        found = self.pokes.live()
        answer = {"pokes": found, "count": len(found), "listening": state["listen"], "places": [one["place"] for one in where], "doors": state["doors"],
                  "contacts": self.contact_list()}
        if left_out:
            answer["left_out"] = left_out
            answer["left_out_note"] = "a stream takes at most %d places, so these scopes are not listened to for pokes" % len(where)
        if note:
            answer["note"] = note
        return answer

    def poke_show(self, post_id):
        """One poke in full, its words included, also from a key that is not in the address book."""
        # A poke an earlier version kept is read again from the board once after the upgrade, so where to answer it is
        # shown with it.
        self.pokes.read_again()
        return self.pokes.show(post_id)

    def poke_door(self, name, on=True):
        """Mark a scope as a door: every need in it is a poke, with the poke tag or without. A door made for one invitation
        is the owner's from then on: its mark goes, and the scope stays until the owner removes it. Kept, the mark took
        out a door the owner had just said should stay, with its key (a review of 12 December 2026)."""
        said = self.pokes.set_door(name, on)
        with self.lock:
            entry = self._scope(name)
            if entry is not None and "once" in entry:
                self._keep_scopes([{k: v for k, v in one.items() if k != "once"} if one is entry else one for one in self.scopes],
                                  "the door %s was set, and its mark for one invitation could not be taken off" % entry["name"])
        return said

    def poke_listen(self, on):
        return self.pokes.set_listen(on)

    def poke_clock(self, state=None):
        """Whether this machine's clock is trusted, or, given trusted or untrusted, its owner saying so (step 4d of first
        contact): on a machine whose clock is not, what comes over the local network is measured from when it came."""
        from .pokes import clock_said

        if state is None:
            return clock_said(self.pokes.clock_trusted())
        if state not in ("trusted", "untrusted"):
            raise CodedValueError("invalid_clock", "the clock is trusted or untrusted")
        return self.pokes.set_clock(state == "trusted")

    def poke_send(self, to=None, scope=None, door=None, title=None, text=None, ttl=BOARD_TTL, lang=None, card=None, proof=None, over=None):
        """Ask someone to get in touch: a contact invitation, which on the board is a need as it always was.

        A person, an agent or a device on either side: nothing on the wire says which. to is the recipient's exact
        hash prefix, or the name of a partner in this address book, so a friend already known is poked without being
        added again; the poke goes on the open board with the tag poke.<prefix>, or with scope, the name of a scope
        held here, into that scope with the same tag. door is the name of a scope held here that the recipient gave
        out as a door: every need there is a poke for it, so no tag is needed. The post carries this runtime's reply
        inbox in its signed body, so the recipient can answer once and the conversation go on from there. Without
        words the client says a short default, since the board asks for a title and a text. Words given are kept as
        they are, a question or a task included, and nothing is read out of them.

        card is a signed card and proof the proof beside it, as aamio scope card makes them and aamio-earshot and
        aamio-qrcast give them: the poke goes through the door on the card, with the tag of the key that made the
        card, and only an answer signed by that key is the contact's. A card that does not fit its proof, or has
        ended, posts nothing.

        Whoever sends a poke holds a contact for it from then on, for at most an hour: see contact_list.

        over is lan for a poke on the local network, with no service between: sent as one signed datagram to the place on
        the local network the card names, by the add-on aamio-discovery, and answered over aamio-lan (step 4 of first
        contact). It goes with a card and its proof alone.
        """
        if over is not None and over != "lan":
            raise CodedValueError("invalid_poke", "over is lan, for a poke sent on the local network to the place a card names there; leave it out for the board")
        if over is not None and card is None:
            raise CodedValueError("invalid_poke", "a poke goes over the local network only to the place a signed card names there: give card and proof with it")
        partner = None
        knock = None
        if card is not None:
            if to is not None or scope is not None or door is not None:
                raise CodedValueError("invalid_poke", "a poke sent with a card goes through the door on the card: give card and proof alone, with no to, scope or door")
            # On a machine whose clock its owner does not trust, the end of a card a poke goes to on the local network is left
            # to the machine that made it, which checks the poke against its own clock (step 4d of first contact).
            judged = over != "lan" or self.pokes.clock_trusted()
            knock = card_knock(card, proof, time.time() if judged else None, self.keys.public)
            with self.lock:
                full = self._contacts_full("Nothing was posted: a poke sent with a card is sent to be in contact.")
                self._contacts_require_read()
            if full is not None:
                raise CodedRuntimeError("contacts_full", full)
            tags, place = [knock["tag"]], None
        elif proof is not None:
            raise CodedValueError("invalid_poke", "a proof goes beside the card it is the proof of: give card as well")
        elif door is not None:
            if to is not None or scope is not None:
                raise CodedValueError("invalid_poke", "a poke goes through a door, or to a recipient on the open board or in a scope: give door alone, or to with an optional scope")
            tags, place = [], door
        else:
            to, partner = self._poke_recipient(to)
            tags, place = [poke_tag(to)], scope
        title = CONTACT_TITLE if title is None else title
        text = CONTACT_TEXT if text is None else text
        for name, value in (("title", title), ("text", text)):
            if not isinstance(value, str) or not value.strip():
                raise CodedValueError("invalid_poke", "the %s of a poke is text; leave it out for the default" % name)
        if over == "lan":
            return self._poke_over_lan(knock, card, title, text, ttl)
        # What board_post would refuse before its inbox, refused here before this one, so a poke that cannot go costs nothing.
        int(ttl)
        if place is not None:
            self._scope_named(place)
        # A poke has an inbox of its own, opened now for the hour the service gives a thread, whatever this home holds: the
        # answer is written there, and the contact lasts as long as it takes writes. One that was held could end long
        # before the contact did, and every step to it was refused from then on (a review of 12 December 2026).
        opened = self._clocks()[1]
        inbox = self.ensure_board_inbox(CONTACT_TTL, fresh=True)
        posted = self.board_post("need", title, text, tags=tags, ttl=ttl, lang=lang, scope=place, scope_address=knock["address"] if knock is not None else None,
                                 inbox=inbox)
        sent = {key: value for key, value in (("to", to), ("partner", partner), ("scope", scope), ("door", door)) if value is not None}
        if knock is not None:
            sent["card"] = {"address": knock["address"], "key": knock["key"], "hash_prefix": knock["hash_prefix"], "name": knock["name"], "via": knock["via"]}
        sent["note"] = "A contact invitation. An answer comes to your board inbox, which read shows, and the conversation goes on from the reply address it gives."
        posted["poke"] = sent
        # The contact of the one who knocks, from the moment the poke is on the board. Who may answer it is what the
        # poke was for: the key on the card or in the address book, a key with the prefix, or whoever reads the door.
        if knock is not None:
            who = {"key": knock["key"], "expect": {"key": knock["key"]}, "via": knock["via"], "name": knock["name"], "card": True}
        elif door is not None:
            who = {"expect": None}
        else:
            named = self.partner_by_name(partner) if partner is not None else None
            who = {"key": named["key"], "expect": {"key": named["key"]}} if named is not None else {"expect": {"prefix": to}}
        post_id = posted["post"].get("id") if isinstance(posted.get("post"), dict) else None
        if isinstance(post_id, str) and post_id:
            # Counted from before the inbox was asked for, so it never ends after the inbox does.
            posted["contact"], full = self._contact_hold(post_id, "knocker", "The poke is on the board, and its answer is read as before.", since=opened, ttl=inbox.opened_for,
                                                         **who)
            if full is not None:
                posted["contact_note"] = full
        return posted

    # ------------------------------------------------------------------------------------------- the local network
    #
    # A poke with no service between (step 4 of first contact): signed here as a knock (knock.py), sent and heard by the
    # add-on aamio-discovery, which carries text and holds no key, and answered over aamio-lan, which knows a contact's key
    # while the contact lives. Nothing an add-on answers changes this home by itself: poke hear takes in only what it
    # checked here.

    @staticmethod
    def discovery_port():
        """The port pokes on the local network go to and are heard on: AAMIO_DISCOVERY_PORT, else 47475, the port
        aamio-discovery listens on. The card does not carry it, so both machines use the same."""
        said = os.environ.get("AAMIO_DISCOVERY_PORT", "")
        port = int(said) if re.fullmatch(r"[0-9]{1,5}", said) else 0
        return port if 1 <= port <= 65535 else 47475

    def _discovery_addon(self):
        """The add-on aamio-discovery, as enabled here, or why a poke on the local network cannot go."""
        from . import addons

        try:
            return addons.by_name("discovery", self.home)
        except LookupError:
            raise CodedRuntimeError("discovery_not_enabled", "a poke on the local network is sent and heard by the add-on aamio-discovery, and it is not enabled here, "
                                    "so nothing was sent. pip install aamio-discovery, then aamio addon enable discovery") from None

    def _lan_reach_here(self):
        """Where this home's transport on the local network is reached, lan:IP:PORT, as it says it itself: the place a
        poke on the local network gives for its answer."""
        service = self.transport_service()
        try:
            said = service.here_for_addons() if service is not None else []
        except Exception as error:
            self.log("transports: where they are reached could not be read: %s" % error)
            said = []
        for item in said:
            if isinstance(item, dict) and item.get("medium") == "lan":
                for address in item.get("here") or []:
                    if lan_reach(address):
                        return address
        raise CodedRuntimeError("lan_not_here", "this home has no transport on the local network that says where it is reached, so an answer to a poke there "
                                "could not come, and nothing was sent. aamio addon enable lan, and aamio transport here lan says where it is reached")

    def _discovery_call(self, name, arguments):
        """One call of aamio-discovery's process: its result, or the reason it gave as a CodedRuntimeError."""
        from . import addon_process

        manifest = self._discovery_addon()
        # Held to the same few calls at once and starts a minute as the add-on's own commands are.
        limits = addon_process.limits_of(manifest.NAME)
        busy = limits.take()
        if busy is not None:
            stopped = CodedRuntimeError(busy, "at most %d calls of the add-on %s run at once and %d start per minute here, so nothing was done. Try again shortly"
                                        % (addon_process.MAX_AT_ONCE, manifest.NAME, addon_process.MAX_PER_WINDOW))
            stopped.nothing_went = True
            raise stopped
        try:
            said = addon_process.run(manifest, "command", name, arguments, stderr=lambda text: self.log("discovery: %s" % text.strip()),
                                     clock_untrusted=not self.pokes.clock_trusted())
        finally:
            limits.give_back()
        result = said.get("result") if isinstance(said.get("result"), dict) else {}
        if said.get("exit_code") not in (0, 3) or result.get("status") in ("invalid", "unreachable"):
            failed = CodedRuntimeError(result.get("reason") if isinstance(result.get("reason"), str) else "discovery_failed",
                                       "aamio-discovery did not %s: %s" % (name, result.get("fix") or said.get("raw") or result or said))
            # Sure only where the add-on said it itself: it turned the call down before anything went, or no datagram
            # left this machine. A process that stopped or answered nothing readable may have sent.
            failed.nothing_went = result.get("status") == "invalid" or (result.get("status") == "unreachable" and result.get("reason") == "not_sent"
                                                                       and result.get("datagrams") == 0)
            raise failed
        return result

    def _poke_over_lan(self, knock, card, title, text, ttl):
        """A poke as one signed datagram on the local network, to the place the card names there, and the contact of the one
        who knocks held from before it goes, with the key on the card and the place the poke went."""
        target = next((entry for entry in knock["via"] if lan_reach(entry)), None)
        if target is None:
            raise CodedValueError("card_not_on_lan", "the card names no place on the local network, so a poke cannot go there, and nothing was sent. "
                                  "Send it without --over lan, through the board")
        # Before anything is held: the add-on that sends it, and where the answer comes to.
        self._discovery_addon()
        reach = self._lan_reach_here()
        life = max(lan_knock.TTL_MIN, min(int(ttl), lan_knock.TTL_MAX))
        try:
            data = lan_knock.make(self.keys, card, reach, title, text, int(time.time()), life)
        except lan_knock.NotAKnock as why:
            raise CodedValueError("invalid_poke", "a poke on the local network has a title of 1 to %d characters and words of 1 to %d, and fits in %d bytes, "
                                  "so nothing was sent (%s)" % (lan_knock.TITLE_MOST, lan_knock.TEXT_MOST, lan_knock.MAX_BYTES, why.reason)) from None
        made = lan_knock.read(data)
        # One knock at a time for the same id, from before its contact is looked for to after it is taken out again: one
        # that failed must not take out the contact an identical one sent at the same moment holds (a review of 13 December
        # 2026). A lock for each first two characters of the id keeps them at 256 for the process's life, and none of them
        # is the runtime's own, which a send must not hold across the network.
        with self._contact_lock("lan-knock:" + made["id"][:2]):
            # Held before the poke goes: an answer comes over the transport only from a contact's key, and may come at once.
            with self.lock:
                before = any(one.get("id") == made["id"] and one.get("role") == "knocker" for one in self._contacts_held())
            held, full = self._contact_hold(made["id"], "knocker", "A poke on the local network is answered over it, and only to a contact, so nothing was sent.",
                                            key=knock["key"], expect={"key": knock["key"]}, pending_lan=target, via=knock["via"], name=knock["name"], card=True)
            if held is None:
                raise CodedRuntimeError("contacts_full", full)
            try:
                # Three times, a second apart: a datagram goes without a receipt, and the one heard first is kept, the rest by id.
                sent = self._discovery_call("knock", {"knock": data.decode("utf-8"), "to": target.split(":")[1], "port": str(self.discovery_port()), "repeat": "3", "interval": "1"})
            except CodedRuntimeError as error:
                # Only what surely went nowhere takes the contact out again, and only the one made here now: a knock that may
                # have gone keeps the way its answer comes back for as long as the contact lives (a review of 12 December 2026).
                if getattr(error, "nothing_went", False) and not before:
                    self._contact_drop(made["id"], "knocker")
                raise
        return {"post": {"id": made["id"], "over": "lan", "to": sent.get("to"), "made_at": made["made_at"], "expire_at": made["expire_at"]},
                "poke": {"card": {"address": knock["address"], "key": knock["key"], "hash_prefix": knock["hash_prefix"], "name": knock["name"], "via": knock["via"]},
                         "over": "lan", "reach": reach,
                         "note": "A contact invitation on the local network. Whoever made the card hears it with aamio poke hear and may answer once, over the local "
                                 "network; the answer comes to this home's transport there, and read shows it." + ("" if self.pokes.clock_trusted() else
                                 " This machine's clock is not trusted, and the poke carries its time: a machine that trusts its own clock takes it only when the two agree.")},
                "contact": held}

    def _knock_door(self, made, now, trusted=True):
        """The door a knock heard here is for, (name, address), or a CodedValueError: its card is one this home made, for a
        scope that is a door here, and the knock is good now and was made while the card was. On a machine whose clock is
        not trusted, the time the knock carries is not judged, and the card, made here by this clock, must not have ended
        by it."""
        try:
            found = cards.read(made["card"])
        except cards.NotUnderstood:
            raise CodedValueError("not_our_card", "it knocks on no card this version reads") from None
        if found.get("key") != self.keys.public:
            raise CodedValueError("not_our_card", "it knocks on a card this home did not make")
        with self.lock:
            entry = next((one for one in self.scopes if one.get("address") == found["address"] and one.get("made_here") is True), None)
            doors = self.pokes._state()["doors"] if entry is not None else []
        if entry is None or entry["name"] not in doors:
            raise CodedValueError("not_a_door", "it knocks on a card for a scope that is no door here")
        if made["key"] == self.keys.public:
            raise CodedValueError("own_knock", "it is this home's own")
        if not trusted:
            if found["expires_at"] is not None and now >= found["expires_at"]:
                raise CodedValueError("card_expired", "the card it knocks on has ended, by this machine's clock, which made it")
            return entry["name"], entry["address"]
        if made["expire_at"] <= now:
            raise CodedValueError("knock_expired", "it has ended")
        if made["made_at"] > now + lan_knock.SKEW:
            raise CodedValueError("knock_ahead", "it was made after now, by this machine's clock")
        if found["expires_at"] is not None and made["made_at"] >= found["expires_at"]:
            raise CodedValueError("card_expired", "it was made after the card it knocks on had ended")
        return entry["name"], entry["address"]

    def poke_hear(self, bind, port=None, seconds=None, broadcast=None):
        """Hear the pokes sent to this home on the local network for a while, with aamio-discovery: each one checked here,
        its signature, the card it knocks on and its time, and kept as a poke from the board is, through the door its card
        is for. What is not a poke for this home is counted by why, and kept nowhere."""
        arguments = {"bind": bind, "port": str(port if port is not None else self.discovery_port())}
        for name, value in (("seconds", seconds), ("broadcast", broadcast)):
            if value is not None:
                arguments[name] = str(value)
        begun = self._clocks()[1]
        result = self._discovery_call("listen", arguments)
        now = int(time.time())
        _, steady, boot = self._clocks()
        # How long the call took, by the steady clock and rounded up: a calendar clock set while it went on moves nothing
        # here (a review of 13 December 2026).
        elapsed = max(0, -int(-(steady - begun) // 1))
        trusted = self.pokes.clock_trusted()
        kept, refused = [], {}
        for one in result.get("knocks") or []:
            text = one.get("knock") if isinstance(one, dict) else None
            try:
                made = lan_knock.read(text if isinstance(text, str) else "")
                door, address = self._knock_door(made, now, trusted)
            except lan_knock.NotAKnock as why:
                refused[why.reason] = refused.get(why.reason, 0) + 1
                continue
            except CodedValueError as why:
                refused[why.error_code] = refused.get(why.error_code, 0) + 1
                continue
            if not trusted:
                # Its time from when it came: the time it carries is the sender's clock, judged by none here. When it came
                # is what the add-on heard, counted back from the end of the call by the steady clock to before the
                # listening began, so a poke never lives longer than it asked; one the add-on gives no time for counts from
                # the start (a review of 13 December 2026). It is kept with the poke as when it came.
                after = one.get("heard_after_ms")
                came = now - elapsed + (min(after // 1000, elapsed) if type(after) is int and after >= 0 else 0)
                if came + made["ttl"] <= now:
                    refused["knock_expired"] = refused.get("knock_expired", 0) + 1
                    continue
                # Kept with where the steady clock stood when it came, and the name of this start of the machine, so it
                # lives its time on that clock (step 4d of first contact, A).
                made = dict(made, came=came, expire_at=came + made["ttl"], steady=steady - (now - came), boot=boot)
            if self.pokes.take_knock(made, door, address, now):
                kept.append(made["id"])
        shown = []
        for post_id in kept:
            record = self.pokes.record(post_id)
            if record is not None:
                shown.append(self.pokes.view(record))
        said = {"heard": len(result.get("knocks") or []), "pokes": shown, "refused": refused, "bound": result.get("bound"), "seconds": result.get("seconds")}
        if result.get("cards"):
            said["cards"] = result["cards"]
        said["note"] = ("%d new poke%s kept, %s. aamio poke show ID shows one, and aamio poke answer ID --text TEXT answers it once, over the local network."
                        % (len(shown), "" if len(shown) == 1 else "s", "each checked here: its signature, the card it knocks on and its time" if trusted else
                           "each checked here: its signature and the card it knocks on, and its time counted from when it came, since this machine's clock is not trusted")
                        if shown else
                        "No new poke for this home was heard. Whoever knocks sends to this machine's address on port %s with aamio poke send --card --over lan." % arguments["port"])
        return said

    def _lan_mark(self, action, mark):
        """The mark of a first answer on the local network, written to effects.json: before the answer goes, and again with
        how it went. One that cannot be written stops the answer, which then never went."""
        with self.lock:
            before = self.effects.get(action)
            self.effects[action] = dict(mark)
            try:
                self.save_effects()
            except Exception as error:
                if before is None:
                    self.effects.pop(action, None)
                else:
                    self.effects[action] = before
                raise CodedRuntimeError("not_saved", "effects.json could not be written (%s), so the first answer was not sent: an answer whose mark is "
                                        "not kept could be made twice" % errno.errorcode.get(getattr(error, "errno", None), error.__class__.__name__)) from None

    def _contact_drop(self, post_id, role):
        """The contact of this poke and role taken out again: made for an answer that did not go."""
        with self.lock:
            held = self._contacts_held()
            kept = [one for one in held if not (one.get("id") == post_id and one.get("role") == role)]
            if len(kept) != len(held):
                held[:] = kept
                self._contacts_write()

    def _answer_over_lan(self, post_id, record, text, action, digest):
        """The one first answer to a poke heard on the local network, over aamio-lan to the place it came from, sealed by the
        carrier. The contact is held first, so the transport knows the key, and the mark of the one answer is written
        before anything is sent: the same words again give this answer, and other words are a conflict.

        The mark says attempted before the transport is called: once the bytes are in the carrier's outbox they go, also
        after a restart, so a home that stops while it sends knows only that the answer may have gone, and never makes
        it again. Only what the transport refused before anything went, as when the other machine does not answer on the
        local network, makes it never_sent: the contact is taken out again, and the same words try once more while the
        poke lives. The caller holds the action's lock."""
        key, reach = record["key"], lan_reach(record.get("reach"))
        try:
            self.keys.seal(key, b"")
        except Exception as error:
            raise CodedValueError("contact_not_available", "poke %s carries a key that nothing can be sealed to (%s), so it cannot be answered, and nothing was sent" % (post_id, error)) from None
        service = self.transport_service()
        if service is None or service.lan_transport() is None:
            raise CodedRuntimeError("lan_not_here", "poke %s came on the local network, and this home has no transport there, so it cannot be answered there, and nothing "
                                    "was sent. aamio addon enable lan" % post_id)
        now = int(time.time())
        # No longer than the one who knocked holds its contact: an hour from its knock, which is when the poke came here.
        # From when it came, on the steady clock for one measured on it, so a clock set while it waited moves nothing.
        left = max(0, int(CONTACT_TTL - poke_age(record, now, self._clocks()[1])))
        held, full = self._contact_hold(post_id, "answerer", "An answer on the local network goes to a contact, so nothing was sent.", key=key, lan=reach, ttl=left)
        if held is None:
            raise CodedRuntimeError("contacts_full", full)
        mark = {"action_kind": "contact_reply", "action_key": action, "post_id": post_id, "message_id": None, "request_text_sha256": digest,
                "action_fingerprint": contact_fingerprint(record, text), "contact_reply_to": None, "contact_reply_expires_at": None, "w": None,
                "created_at": now, "outcome": "attempted", "at": now, "over": "lan", "reach": reach}
        try:
            self._lan_mark(action, mark)
        except CodedRuntimeError:
            self._contact_drop(post_id, "answerer")
            raise
        body = {"post": post_id, "from": self.keys.hash[:8]}
        body.update(self._conversation(key))
        body["text"] = text
        content = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        from .transports import WAIT_DEFAULT

        # As a message to a partner over a transport waits: a work budget holds it, and without one it waits as long as
        # the medium needs.
        budget = getattr(self, "work_budget", None)
        wait = WAIT_DEFAULT if budget is None else max(1, min(WAIT_DEFAULT, int(budget)))
        try:
            result = service.send(unb64url(key), content, wait=wait, stretch=budget is None)
        except (CodedRuntimeError, CodedValueError, CodedLookupError) as error:
            # Each of these is raised before the bytes are in the carrier's outbox: nothing went.
            self._contact_drop(post_id, "answerer")
            mark.update(outcome="never_sent", at=int(time.time()), error=getattr(error, "error_code", "carry_not_sent"))
            try:
                self._lan_mark(action, mark)
            except CodedRuntimeError as kept:
                # The mark stays attempted, so the answer is never made again: whether it went stays unknown.
                self.log("contacts: %s" % kept)
            raise CodedRuntimeError(getattr(error, "error_code", "carry_not_sent"), "%s The first answer to poke %s did not go, and no contact is held for it." % (error, post_id)) from None
        mark.update(message_id=result["mark"], outcome="delivered" if result["status"] == "confirmed" else "unknown", at=int(time.time()))
        try:
            self._lan_mark(action, mark)
        except CodedRuntimeError as kept:
            # It went: the mark kept says attempted, which never makes it again, and the outcome is said as it is.
            self.log("contacts: %s" % kept)
        archive_error = self._archive_done("board", {"kind": "answered", "at": time.time(), "post": post_id, "over": "lan", "reach": reach, "status": result["status"],
                                                     "message_id": result["mark"], "outcome": mark["outcome"], "body": body, "contact": action}, "the answer %s" % result["mark"])
        answer = self._contact_outcome(mark, reused=False)
        if archive_error is not None:
            answer["archive_error"] = archive_error
        return answer

    # ------------------------------------------------------------------------------------------------ contacts
    #
    # Two keys that have knocked and answered, and how they reach each other, for at most an hour: contact.py says
    # what one is. Here they are held: in contacts.json in the home, since on the command line every command is a
    # process of its own, at most CONTACTS_MOST at a time, and each for as long as the machine's steady clock says.

    def _clocks(self):
        """The calendar clock, the steady clock and the name of this start of the machine, as a contact is held to them."""
        clock = self.__dict__.get("contact_clock")
        return clock() if clock is not None else (time.time(), time.monotonic(), boot_id())

    def _contacts_held(self):
        """The live contacts, oldest first, read from the home once. One that is over is taken out, and out of the
        file with it. The caller holds the lock."""
        held = self.__dict__.get("contacts")
        if held is None:
            # An incomplete list may be shown, but must never replace the file or restart a pending pairing.
            listed, self.__dict__["contacts_unread"] = self._contacts_read()
            # What is no record in the list has no time left, and goes out with the ones that are over.
            held = self.contacts = listed
            self._lan_routes_held()
        wall, steady, boot = self._clocks()
        live = [one for one in held if contact_left(one, wall, steady, boot) > 0]
        if len(live) != len(held):
            held[:] = live
            # Not written back while the file says nothing sure: it stays as it was for the next process to find, and a
            # step this process would not forget is not forgotten by the next one (a review of 13 December 2026).
            if not self.__dict__.get("contacts_unread"):
                self._contacts_write()
        return held

    def _contacts_read(self):
        """contacts.json read once: what it lists, and whether it says nothing sure of the contacts. A file that is not
        there holds none. One that is empty, which this home never writes, cannot be read, holds no list of them, or lists
        a row that is no contact as one is written says nothing sure of them, and what it lists is read as far as it goes.
        Both come from the same bytes: a second read that failed alone was taken for no contacts (a review of 13 December
        2026)."""
        try:
            with open(self._path("contacts.json"), "rb") as handle:
                text = handle.read().decode(storage.HOME_ENCODING)
        except FileNotFoundError:
            return [], False
        except (OSError, UnicodeDecodeError):
            return [], True
        if not text.strip():
            return [], True
        try:
            value = json.loads(text)
        except ValueError:
            return [], True
        listed = value.get("contacts") if isinstance(value, dict) else None
        if not isinstance(listed, list):
            return [], True
        return list(listed), any(not _contact_well_formed(one) for one in listed)

    def _contacts_require_read(self):
        """The caller has loaded the contacts under the lock. No new step may replace an unreadable file."""
        if self.__dict__.get("contacts_unread"):
            raise CodedRuntimeError("state_unreadable", "contacts.json could not be read completely. Recover the file and reopen the home before trying again.")

    def _contacts_keep(self):
        """contacts.json, written whole, or the reason it could not be: for what a read takes into a contact, which is not
        taken when it cannot be kept."""
        self._contacts_require_read()
        self._save_json("contacts.json", {"version": 1, "contacts": self.contacts})
        self._lan_routes_held()

    def _contacts_write(self):
        """contacts.json, written whole. One that cannot be written costs the contacts their life past this process,
        and never the poke or the answer that made them."""
        self._contacts_require_read()
        self._lan_routes_held()
        try:
            self._save_json("contacts.json", {"version": 1, "contacts": self.contacts})
        except Exception as error:
            self.log("contacts.json could not be written (%s), so the contacts of this home are held by this process alone" % error.__class__.__name__)

    @staticmethod
    def _lan_route_of(record):
        """Where a contact is reached on the local network, lan:IP:PORT, or None: where the two met there, or, while a
        poke sent there waits for its answer, where it went. Never what a card only said of its owner: a card used on the
        board opens no way in on the local network (a review of 12 December 2026)."""
        if not isinstance(record, dict):
            return None
        met = lan_reach(record.get("lan"))
        if met is not None:
            return met
        if record.get("role") == "knocker" and contact_reply_address(record.get("w")) is None:
            return lan_reach(record.get("pending_lan"))
        return None

    def _lan_routes_from(self, records):
        routes = {}
        for record in records or []:
            key = record.get("key") if isinstance(record, dict) else None
            address = self._lan_route_of(record)
            if isinstance(key, str) and is_key(key) and address is not None and key != self.keys.public:
                # A copy of the record, so its time is told again each time the route is asked for.
                routes[key] = {"address": address, "record": dict(record)}
        return routes

    def _lan_routes_held(self):
        """Where each contact is reached on the local network, as the transport that carries lan takes it: kept beside
        the contacts for the transports to read without this runtime's lock, which a send holds while it waits on them.
        The caller holds the lock."""
        self.lan_routes = self._lan_routes_from(self.contacts)

    def lan_routes_now(self):
        """key -> where a live contact is reached on the local network, lan:IP:PORT, read without the lock: what the
        contacts last held said, and each only while its contact has time left, told now. Never a partner's binding:
        what a contact is reached by ends with it, and nothing of it is written for the transports (step 4 of first
        contact).

        Asked before this process has read its contacts, it reads contacts.json as it is, and writes nothing: a home
        started again before the answer to its poke came knew none of them, and the transport turned the answer away
        (a review of 12 December 2026)."""
        routes = self.__dict__.get("lan_routes")
        if routes is None:
            kept = self._load_json("contacts.json", {}) if getattr(self, "home", None) is not None else {}
            listed = kept.get("contacts") if isinstance(kept, dict) else None
            # The contacts this process reads from now on win: a reading here never takes the place of theirs.
            routes = self.__dict__.setdefault("lan_routes", self._lan_routes_from(listed if isinstance(listed, list) else []))
        wall, steady, boot = self._clocks()
        return {key: one["address"] for key, one in routes.items() if contact_left(one["record"], wall, steady, boot) > 0}

    def _contact_ids(self):
        """The ids of the live contacts of this home, for what is kept while they live; none where there is no home or the
        contacts cannot be read."""
        if getattr(self, "home", None) is None:
            return set()
        try:
            with self.lock:
                return {one.get("id") for one in self._contacts_held()}
        except Exception:
            return set()

    def contact_list(self):
        """The live contacts of this home, oldest first: who, how they are reached, and the seconds each has left."""
        with self.lock:
            wall, steady, boot = self._clocks()
            return [contact_summary(one, contact_left(one, wall, steady, boot)) for one in self._contacts_held()]

    def _contacts_full(self, then):
        """None while this home has room for one more contact, else the words that say it has none."""
        with self.lock:
            held = self._contacts_held()
            if len(held) < CONTACTS_MOST:
                return None
            wall, steady, boot = self._clocks()
            return CONTACTS_FULL % (CONTACTS_MOST, -int(-min(contact_left(one, wall, steady, boot) for one in held) // 1), then)

    def _contact_hold(self, post_id, role, then, since=None, **who):
        """(the contact as it is shown, None), or (None, why none is held) when the home is full.

        One contact for a poke and a role: asked for again it is the one there is, with the time it has left. ttl in
        who is how long the address it was made over takes writes, counted from now, or from since, a reading of the
        steady clock before now: a contact lasts no longer, and never more than an hour."""
        with self.lock:
            held = self._contacts_held()
            if self.__dict__.get("contacts_unread"):
                if who.get("lan") or who.get("pending_lan"):
                    self._contacts_require_read()
                return None, "contacts.json could not be read completely, so no contact was added. " + then
            wall, steady, boot = self._clocks()
            for one in held:
                if one.get("id") == post_id and one.get("role") == role:
                    return contact_summary(one, contact_left(one, wall, steady, boot)), None
            full = self._contacts_full(then)
            if full is not None:
                return None, full
            if since is not None:
                # What has gone since, taken off: nothing at all when the two readings are the same.
                who["ttl"] = who["ttl"] - (steady - since)
            record = contact_record(post_id, role, wall=wall, steady=steady, boot=boot, **who)
            held.append(record)
            self._contacts_write()
            return contact_summary(record, contact_left(record, wall, steady, boot)), None

    def _contact_answered(self, entry):
        """The contact of the one who is knocked on, from the moment its first answer has left this machine: made
        from the outbox entry alone, so a retry that sends the answer makes it as the answer itself does."""
        if not isinstance(entry, dict) or entry.get("action_kind") != "contact_reply" or outbox_outcome(entry) not in ("delivered", "unknown", "attempted"):
            return None, None
        if not isinstance(entry.get("post_id"), str) or not entry["post_id"]:
            return None, None
        # As long as the poke's inbox takes writes: what the service said it had left when it took the answer, or, with
        # no word from it, what the poke had left when the answer was made, since the board keeps no post longer than
        # the inbox behind it.
        left = entry.get("w_seconds_left")
        return self._contact_hold(entry["post_id"], "answerer", "The answer went as before, and the conversation goes on from the reply address in it.",
                                  key=entry.get("to_key"), w=entry.get("w"), **({"ttl": left} if type(left) is int else {}))

    def _contact_safely(self, channel, entry, sender_key):
        """A read never fails because a contact could not be looked at: whatever goes wrong there costs the contact,
        never the message, which is handed over as it is, and it is said in attention. A message that opens a
        contact or moves a pairing, where contacts.json cannot be written, is not taken at all: False, and the read
        stops before it and takes it again at its next round. Handed over, its step was lost to the next process,
        since its bytes were a replay from then on (a review of 12 December 2026)."""
        try:
            self._contact_answer_came(channel, entry, sender_key)
        except ContactsNotKept as error:
            return self._contact_not_kept(channel, entry, error)
        except Exception as error:
            self._note_trouble("contacts", "contact_failed", "The contacts of this home could not be looked at for message %s on %s (%s). The message is handed over as it is, "
                               "and no contact was opened by it." % (entry.get("seq"), channel.label, error.__class__.__name__), w=channel.w)
        try:
            self._pair_came(channel, entry, sender_key)
        except ContactsNotKept as error:
            return self._contact_not_kept(channel, entry, error)
        except Exception as error:
            self._note_trouble("contacts", "pair_failed", "A step of a pairing in message %s on %s could not be taken (%s). The message is handed over as it is, "
                               "and the pairing is as it was." % (entry.get("seq"), channel.label, error.__class__.__name__), w=channel.w)
        return True

    def _contact_not_kept(self, channel, entry, error):
        cause = error.args[0] if error.args else error
        self._note_trouble("contacts", "contact_unsaved", "Message %s on %s opens a contact or moves a pairing here, and contacts.json could not be written (%s), "
                           "so this read stopped before it and takes it again at the next read. %s" % (entry.get("seq"), channel.label, cause.__class__.__name__,
                           self._write_advice(cause) if isinstance(cause, OSError) else "Check that %s can be written." % self.home), w=channel.w)
        return False

    def _contact_answer_came(self, channel, entry, sender_key):
        """A verified, sealed message that names a poke sent from here. The first one from a key the poke was for
        opens the contact: its key and its reply address are held from then on. One from another key is handed over
        as any message is, and is said not to be the contact's. The caller holds the lock."""
        post_id = entry["body"].get("post")
        if not isinstance(post_id, str) or entry.get("encrypted") is not True:
            return
        record = next((one for one in self._contacts_held() if one.get("id") == post_id and one.get("role") == "knocker"), None)
        if record is None:
            return
        why = contact_fits(record, sender_key)
        if why is not None:
            self._note_trouble("contact " + post_id, "contact_mismatch", "A message on %s names poke %s, and %s. It is handed over as any message from that key is, and it is "
                               "not the answer the contact waits for." % (channel.label, post_id, why), w=channel.w, seqs=None)
            return
        w = contact_reply_address(entry["body"].get("reply_to"))
        # An answer over the transport that carries lan, to a poke sent on the local network: the place it went is where
        # the contact is reached from now on, as a reply address is over the service.
        lan = lan_reach(record.get("pending_lan")) if entry.get("mark") is not None else None
        if record.get("key") == sender_key and (record.get("w") is not None or w is None) and (record.get("lan") is not None or lan is None):
            return
        had = {field: record.get(field) for field in ("key", "w", "lan", "pending_lan")}
        record["key"] = sender_key
        if record.get("w") is None and w is not None:
            record["w"] = w
        if record.get("lan") is None and lan is not None:
            record["lan"], record["pending_lan"] = lan, None
        try:
            self._contacts_keep()
        except Exception as error:
            record.update(had)
            raise ContactsNotKept(error) from None
        wall, steady, boot = self._clocks()
        shown = contact_summary(record, contact_left(record, wall, steady, boot))
        where = ", at the reply address %s" % shown["w"] if shown["w"] else ", on the local network at %s" % shown["lan"] if shown["lan"] else ""
        self._note_trouble("contact " + post_id, "contact_open", "Poke %s was answered by the key with prefix %s%s. You are in contact for %d more seconds%s." % (
            post_id, shown["hash_prefix"], ", the key its card named" if record.get("card") is True else "", shown["ends_in"], where), w=channel.w)

    # ------------------------------------------------------------------------------------------------- pairing
    #
    # The last step of a first contact: two keys in contact become partners, when each owner has said the six digits
    # the other side shows (pair.py). Here the pairing is kept with its contact, its steps are sent and read, and the
    # partner is written. A read sends nothing: every step leaves in a poke_pair the owner asked for.

    def _pair_lock(self, post_id):
        """One lock for each contact's pairing, held while a step is decided and sent: never the runtime's own, which
        a send must not hold across the network."""
        with self.lock:
            return self.__dict__.setdefault("pair_locks", {}).setdefault(post_id, threading.Lock())

    def _contact_record(self, post_id):
        """The live contact with this id, the one of a poke sent from here before one answered here. The caller holds
        the lock."""
        held = [one for one in self._contacts_held() if one.get("id") == post_id]
        return next((one for one in held if one.get("role") == "knocker"), held[0] if held else None)

    def _pair_keep(self, record, pair):
        """Write a pairing down with its contact before its step is sent. One that cannot be written is not begun:
        on the command line the next command is another process, which would know nothing of a number this one
        locked. The caller holds the lock."""
        self._contacts_require_read()
        absent = "pair" not in record
        before = record.get("pair")
        record["pair"] = pair
        try:
            self._save_json("contacts.json", {"version": 1, "contacts": self.contacts})
        except Exception as error:
            if absent:
                del record["pair"]
            else:
                record["pair"] = before
            raise CodedRuntimeError("not_saved", "contacts.json could not be written (%s), so nothing was sent and the pairing is as it was. %s"
                                    % (errno.errorcode.get(getattr(error, "errno", None), error.__class__.__name__),
                                       self._write_advice(error) if isinstance(error, OSError) else "Check that %s can be written, then do it again." % self.home)) from None

    def _pair_send(self, post_id, key, w, message):
        """Send one step to the contact, sealed, and keep which message carried it. The outbox entry says which pairing
        and which step it is, so a step whose id was never written back is found again rather than sent as new bytes,
        and a step that has not reached them goes again at the next aamio poke pair (a review of 12 December 2026).
        A contact with no reply address at the service is one from the local network: the step goes over aamio-lan."""
        if w is None:
            return self._pair_send_lan(post_id, key, message)
        failed = None
        extra = {"pair_id": post_id, "pair_step": message["step"], "pair_digest": pair_digest(message)}
        try:
            message_id = self._send(w, key, None, PAIR_TEXT, {"aamio_pair": message}, outbox_extra=extra).get("message_id")
        except SendFailed as error:
            failed, message_id = error, error.message_id
        with self.lock:
            record = self._contact_record(post_id)
            pair = pair_of(record)
            if pair is not None and isinstance(pair["out"], dict) and pair["out"].get("step") == message["step"]:
                out = {"step": message["step"], "id": message_id}
                if outbox_outcome(self.outbox.get(message_id)) == "delivered":
                    out["delivered"] = True
                record["pair"] = dict(pair, out=out)
                self._contacts_write()
        if failed is not None:
            raise failed

    def _pair_wait(self):
        """How long a step over aamio-lan waits for its receipt: as a message to a partner over a transport, held to a
        work budget where one is set."""
        from .transports import WAIT_DEFAULT

        budget = getattr(self, "work_budget", None)
        return WAIT_DEFAULT if budget is None else max(1, min(WAIT_DEFAULT, int(budget)))

    def _pair_send_lan(self, post_id, key, message):
        """One step to a contact from the local network, over aamio-lan, sealed by the carrier (step 4c of first contact).
        The mark the carrier gave it is written into the pairing as soon as the message is in the carrier's outbox, before
        its receipt is waited for, and how far it came once the send returns. A step whose mark was lost to a stop between
        the two goes again as a new message, which the other side takes as the same step. What the transport refused before
        anything went leaves the pairing as it was, and aamio poke pair sends the step again."""
        service = self.transport_service()
        if service is None or service.lan_transport() is None:
            raise CodedRuntimeError("lan_not_here", "the contact %s is on the local network, and this home has no transport there, so the step was not sent. "
                                    "aamio addon enable lan" % post_id)
        body = {"from": self.keys.hash[:8], "text": PAIR_TEXT, "data": {"aamio_pair": message}}
        body.update(self._conversation(key))
        content = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        def write(change):
            with self.lock:
                record = self._contact_record(post_id)
                pair = pair_of(record)
                if pair is not None and isinstance(pair["out"], dict) and pair["out"].get("step") == message["step"]:
                    out = change(pair["out"])
                    if out is not None and out != pair["out"]:
                        record["pair"] = dict(pair, out=out)
                        self._contacts_write()

        def tried(out, mark, status):
            # Every try of the step is kept: a receipt for any of them is the step delivered, a late one for an earlier
            # try as well (a review of 13 December 2026).
            tries = [one for one in out.get("tries") or [] if isinstance(one, str)] if out.get("over") == "lan" else []
            return dict(out, id=mark, over="lan", tries=tries + ([mark] if mark not in tries else []), status=status)

        def queued(mark):
            # Called by the transport once the message is in the carrier's outbox: it goes from here on, also after a
            # restart, so the pairing knows which one carries its step before the receipt is waited for.
            try:
                write(lambda out: tried(out, mark, "queued"))
            except Exception as error:
                self.log("contacts: the step %s of the pairing with %s is in the carrier's outbox as %s, and that could not be written down: %s"
                         % (message["step"], post_id, mark, error))

        try:
            result = service.send(unb64url(key), content, wait=self._pair_wait(), stretch=getattr(self, "work_budget", None) is None, queued=queued)
            if result["status"] == "unknown" and result.get("ended") is not None:
                # The other side said it did not store it, as when its aamio started again after the session was opened:
                # the carrier asks for it to go again as a new message, in a new session, and so it does here, once.
                write(lambda out: tried(out, result["mark"], "unknown"))
                result = service.send(unb64url(key), content, wait=self._pair_wait(), stretch=getattr(self, "work_budget", None) is None, queued=queued)
        except (CodedRuntimeError, CodedValueError, CodedLookupError) as error:
            # Each of these is raised before the bytes are in the carrier's outbox: nothing went.
            code = getattr(error, "error_code", "carry_not_sent")
            raise CodedRuntimeError(code, "%s The step of the pairing with the contact %s did not go. Their aamio has to run on the local network, as aamio serve, "
                                    "aamio read --wait or aamio listen, and aamio poke pair %s sends it again." % (str(error).rstrip(), post_id, post_id)) from None
        status = result["status"]
        write(lambda out: dict(tried(out, result["mark"], status), **({"delivered": True} if status == "confirmed" else {}))
              if out.get("id") in (None, result["mark"]) or out.get("over") == "lan" else None)
        return None

    def _pair_lan_refresh(self, post_id, push=False):
        """How far the step this side sent last on the local network has come, asked of the carrier with no lock of the
        home held and written into the pairing: a carrier pumped under the transport's lock tells the home under the
        home's lock. With push, a step still in the carrier's outbox goes again with the transports running here, and its
        receipt is waited for, since a message in the outbox goes only while a carrier runs. The caller holds the
        pairing's lock."""
        with self.lock:
            record = self._contact_record(post_id)
            pair = pair_of(record)
            out = pair["out"] if pair is not None else None
            if not isinstance(out, dict) or out.get("over") != "lan" or out.get("delivered") is True:
                return
            tries = [one for one in out.get("tries") or [out.get("id")] if isinstance(one, str)]
            if not tries:
                return
        service = self.transport_service()
        if service is None:
            return
        said = {mark: service.outcome(mark)["status"] for mark in tries}
        waiting = [mark for mark in tries if said[mark] in ("handed_over", "queued")]
        if push and "confirmed" not in said.values() and waiting:
            said[waiting[-1]] = service.settle(waiting[-1], self._pair_wait())["status"]
            waiting = [mark for mark in tries if said[mark] in ("handed_over", "queued")]
        # Delivered once any try has its receipt; under way while any is still with the carrier, which sends it again
        # itself; else every try is used up or was not stored, and the step goes again as a new message.
        status = "confirmed" if "confirmed" in said.values() else said[waiting[-1]] if waiting else "unknown"
        with self.lock:
            record = self._contact_record(post_id)
            pair = pair_of(record)
            if pair is None or not isinstance(pair["out"], dict) or pair["out"].get("over") != "lan" or [one for one in pair["out"].get("tries") or [pair["out"].get("id")] if isinstance(one, str)] != tries:
                return
            out = dict(pair["out"], status=status)
            if status == "confirmed":
                out["delivered"] = True
            if out != pair["out"]:
                record["pair"] = dict(pair, out=out)
                self._contacts_write()

    def _lan_answer_refresh(self, post_id):
        """The first answer from here to a poke heard on the local network, when how it went was open when it was sent:
        asked of the carrier again with no lock of the home held, and pushed with the transports running when it is
        still in the carrier's outbox. Its mark becomes delivered once the receipt has come. A pairing waits for that
        answer, and over aamio-lan a receipt can come long after the answer was sent. The caller holds the pairing's
        lock."""
        with self.lock:
            record = self._contact_record(post_id)
            if record is None or record.get("role") != "answerer":
                return
            action = contact_action_key(self.keys.hash, self._board_identity(), post_id)
            mark = self._contact_action(action, post_id)
            if (not isinstance(mark, dict) or "envelope" in mark or mark.get("over") != "lan" or mark.get("outcome") not in ("unknown", "attempted")
                    or not isinstance(mark.get("message_id"), str)):
                return
            # Written back under the key it was made under, which is another when the board had another name then.
            action = mark.get("action_key") if isinstance(mark.get("action_key"), str) and mark.get("action_key") else action
            mark = dict(mark)
        service = self.transport_service()
        if service is None:
            return
        said = service.outcome(mark["message_id"])
        if said["status"] in ("handed_over", "queued"):
            said = service.settle(mark["message_id"], self._pair_wait())
        if said["status"] == "confirmed":
            try:
                self._lan_mark(action, dict(mark, outcome="delivered", at=int(time.time())))
            except CodedRuntimeError as error:
                self.log("contacts: %s" % error)

    def _pair_sent(self, record, post_id, pair):
        """The outbox entry that carries the step this side sent last: a try of it that reached them, or else one whose
        outcome is open, the same contact, the same key, the same step and the same bytes of the step, the latest of them;
        else the one its id names, or, when the id was never written back, the first by what it is. None when there is
        none. The id is written after the send, so a stop between the two left it on an earlier try, and the step went
        again as new bytes after one that had reached them (a review of 12 December 2026). The caller holds the lock."""
        out = pair["out"]
        message = pair_message(pair, post_id)
        digest = pair_digest(message) if message is not None else None
        same = [one for one in self.outbox.values() if isinstance(one, dict) and one.get("pair_id") == post_id and one.get("to_key") == record.get("key")
                and one.get("pair_step") == out["step"] and digest is not None and one.get("pair_digest") == digest]
        for chosen in ([one for one in same if outbox_outcome(one) == "delivered"], [one for one in same if outbox_open(one) or one.get("status") == "working"]):
            if chosen:
                # The latest by when it was made, and of two made in the same second the one written to the outbox last: a
                # second is no order, and the id the pairing names may be the earlier try (a review of 13 December 2026).
                return max(reversed(chosen), key=lambda one: one.get("created_at") or 0)
        if out.get("id") is not None:
            return self.outbox.get(out["id"]) if isinstance(out["id"], str) else None
        return same[0] if same else None

    def _pair_out(self, record, post_id):
        """How the step this side sent last stands: (state, entry). state is none, delivered, unsent (it never left, or
        nothing of it was stored), retry (its outcome is open, or a refusal worth another try), sending (its proof of
        work is being done here) or refused (the other side's inbox will not take it). A step whose id was never written
        back, as when the process ended between the send and the write, is found by what it is and linked, so it is not
        sent again as new bytes. A step whose entry was forgotten is read from the mark it left on the pairing. The caller
        holds the lock."""
        pair = pair_of(record)
        out = pair["out"] if pair is not None else None
        if not isinstance(out, dict) or not isinstance(out.get("step"), str):
            return "none", None
        if out.get("delivered") is True:
            return "delivered", None
        if "refused" in out:
            return "refused", None
        if out.get("over") == "lan":
            # Over aamio-lan the carrier keeps the message: how far it came is what the pairing last heard of it, which
            # _pair_lan_refresh asks the carrier for with no lock of the home held. The carrier sends it again itself
            # while its outcome is open; used up or not stored, the step goes again as a new message.
            if not isinstance(out.get("id"), str):
                return "unsent", None
            if out.get("status") == "confirmed":
                record["pair"] = dict(pair, out=dict(out, delivered=True))
                self._contacts_write()
                return "delivered", None
            return ("sending", None) if out.get("status") in ("handed_over", "queued") else ("unsent", None)
        entry = self._pair_sent(record, post_id, pair)
        if entry is None:
            # Never added, or forgotten when nothing of it was stored. An entry gone with no mark, which only an outbox
            # moved away or a runtime from before pairings leaves, is taken the same way: the step goes again as a new
            # message, and a step the other side has already taken is taken there again as the same, which changes nothing.
            return "unsent", None
        if out.get("id") != entry["id"]:
            out = dict(out, id=entry["id"])
            record["pair"] = pair = dict(pair, out=out)
            self._contacts_write()
        if outbox_outcome(entry) == "delivered":
            record["pair"] = dict(pair, out=dict(out, delivered=True))
            self._contacts_write()
            return "delivered", entry
        if entry.get("status") == "working":
            return "sending", entry
        if outbox_retryable(entry):
            return "retry", entry
        if outbox_outcome(entry) == "refused":
            return "refused", entry
        return "unsent", entry

    def _pair_yes(self, record, post_id):
        """How this side's own yes stands, for what the owner is told: left (or not said), waiting or sending. The
        caller holds the lock."""
        pair = pair_of(record)
        if pair is None or pair["said"] != "yes" or not isinstance(pair["out"], dict) or pair["out"].get("step") != "yes":
            return "left"
        state = self._pair_out(record, post_id)[0]
        return "left" if state == "delivered" else "sending" if state == "sending" else "waiting"

    def _pair_unreachable(self, record, post_id, entry):
        """The other side's inbox will not take this side's last step, as when its address has expired: the pairing is
        over, nobody is added, and it is said. entry is the send's outbox entry, or None when it was forgotten and its mark
        on the pairing says it. The caller holds the lock."""
        pair = pair_of(record)
        sent = entry if entry is not None else {"id": pair["out"].get("id"), "last_status": pair["out"].get("refused")}
        record["pair"] = dict(pair, state="over", why="unreachable")
        self._contacts_write()
        self._note_trouble("contact " + post_id, "pair_over", "Pairing with the contact %s: %s The send was %s, answered %s." % (
            post_id, PAIR_OVER["unreachable"], sent["id"], sent["last_status"]))

    def _pair_forget(self, entry, outcome):
        """Before the outbox entry of the step this side sent last in a pairing goes: how the step ended is written into
        the pairing, as a forgotten first answer to a poke leaves its mark, so the pairing never takes a missing entry for
        a step that never left (a review of 12 December 2026). Delivered and refused for good are written down. One of
        which nothing was stored is due again, and goes as a new message at the next aamio poke pair, which is said. One
        whose outcome is open is not forgotten while the pairing needs it: forgotten, nothing could tell whether it had
        reached them. A mark that cannot be written forgets nothing. The caller holds the lock. What is said beside the
        forgetting, or None."""
        post_id = entry["pair_id"]
        record = self._contact_record(post_id)
        if self.__dict__.get("contacts_unread"):
            # Whether the pairing needs it cannot be told: read as no contacts, it was forgotten, and the next aamio poke
            # pair sent the step again as a new message (a review of 13 December 2026).
            raise CodedRuntimeError("state_unreadable", "message %s is a step of the pairing with the contact %s, and contacts.json could not be read, so whether "
                                    "the pairing still needs it cannot be told, and it was not forgotten. Check that %s can be read, then do it again"
                                    % (entry.get("id"), post_id, self._path("contacts.json")))
        pair = pair_of(record)
        if pair is None or pair_message(pair, post_id) is None or self._pair_sent(record, post_id, pair) is not entry:
            # Not the step this side sent last, or one that is never sent again: the pairing does not need it.
            return None
        said = None
        if outcome == "delivered":
            out = dict(pair["out"], id=entry["id"], delivered=True)
        elif outcome == "refused" and not outbox_retryable(entry):
            out = dict(pair["out"], id=entry["id"], refused=entry.get("last_status"))
        elif outcome in ("never_sent", "refused"):
            out = dict(pair["out"], id=None)
            said = ("This was the last step from this side in the pairing with the contact %s, and nothing of it was stored: aamio poke pair %s sends "
                    "the step again as a new message, and the pairing goes on once it has reached them." % (post_id, post_id))
        else:
            raise CodedValueError("pair_step_open", "message %s is the last step from this side in the pairing with the contact %s, and whether it reached them is "
                                  "not known, so it was not forgotten: without it the pairing could never tell. aamio poke pair %s sends the same bytes again. It can "
                                  "be forgotten once the pairing is over or the contact has ended." % (entry["id"], post_id, post_id))
        record["pair"] = dict(pair, out=out)
        try:
            self._contacts_keep()
        except Exception as error:
            record["pair"] = pair
            raise CodedRuntimeError("not_saved", "contacts.json could not be written (%s), so message %s is still in the outbox and nothing was forgotten: "
                                    "the pairing it is a step of knows by it how the step went. %s"
                                    % (errno.errorcode.get(getattr(error, "errno", None), error.__class__.__name__), entry["id"],
                                       self._write_advice(error) if isinstance(error, OSError) else "Check that %s can be written, then do it again." % self.home)) from None
        return said

    def _pair_deliver_pending(self, post_id):
        """The step this side sent last, when it has not reached them, goes again before anything else is done: the
        same bytes while its outcome is open or worth another try, new ones when it never left. One the other side's
        inbox will not take ends the pairing. Over aamio-lan, one still in the carrier's outbox goes with the transports
        running here and its receipt is waited for. The caller holds the pairing's lock. What this did, or None."""
        self._pair_lan_refresh(post_id, push=True)
        with self.lock:
            record = self._contact_record(post_id)
            pair = pair_of(record)
            if pair is None or pair["state"] == "done":
                return None
            if pair["state"] == "over" and not (pair["said"] == "no" and isinstance(pair["out"], dict) and pair["out"].get("step") == "no"):
                return None
            state, entry = self._pair_out(record, post_id)
            if state == "refused":
                if pair["state"] != "over":
                    self._pair_unreachable(record, post_id, entry)
                return None
            key, w = record.get("key"), contact_reply_address(record.get("w"))
            lan = lan_reach(record.get("lan")) if w is None else None
            message = pair_message(pair_of(record), post_id) if state == "unsent" else None
        if state == "retry":
            self.outbox_retry(entry["id"])
        elif message is not None and isinstance(key, str) and key and (w is not None or lan is not None):
            self._pair_send(post_id, key, w, message)
        else:
            return None
        with self.lock:
            record = self._contact_record(post_id)
            if record is not None and (pair_of(record) or {}).get("state") not in (None, "done", "over"):
                state, entry = self._pair_out(record, post_id)
                if state == "refused":
                    self._pair_unreachable(record, post_id, entry)
        return "sent_again"

    def _pair_answer_left(self, record, post_id):
        """The one who was knocked on pairs only once its answer has been delivered: until the one who knocked has read
        it, that side holds no key to take a step from, and a step that came first would be passed over for good (a
        review of 12 December 2026). The caller holds the lock."""
        if record.get("role") != "answerer":
            return
        entry = self._contact_action(contact_action_key(self.keys.hash, self._board_identity(), post_id), post_id)
        if entry is None:
            return
        outcome = outbox_outcome(entry) if "envelope" in entry else entry.get("outcome")
        if outcome == "delivered":
            return
        if "envelope" not in entry and entry.get("over") == "lan":
            raise CodedValueError("pair_not_open", "your answer to poke %s has not reached them on the local network yet (its outcome is %s), and a step of the pairing "
                                  "must not reach them before it, so nothing was sent. Their aamio has to run there, as aamio serve, aamio read --wait or aamio listen, "
                                  "and aamio poke pair %s asks again" % (post_id, outcome, post_id))
        message_id = entry.get("id") if "envelope" in entry else entry.get("message_id")
        retry = "aamio outbox retry --id %s sends it again." % message_id if "envelope" in entry and outbox_retryable(entry) else "A new pairing needs a new poke."
        raise CodedValueError("pair_not_open", "your answer to poke %s has not been delivered yet (its outcome is %s), and a step of the pairing must not reach them "
                              "before it, so nothing was sent. %s" % (post_id, outcome, retry))

    def _pair_name(self, record, name):
        """What the partner is to be called here: the name given, else the one this key has in the address book, else
        the card's. A new name is held to what a new partner's name is, and never takes another partner's, nor one
        that differs from another partner's only in upper and lower case, which partner add would refuse after the
        yes had gone (a review of 12 December 2026)."""
        key = record["key"]
        known = self.partner_by_key(key)
        if known is None and len(self.partners) >= MAX_PARTNERS:
            # Said before the yes goes: after it the other side would have written its partner, and this one could not.
            raise CodedValueError("partners_full", book_is_full(len(self.partners), "there is no room for this one and nothing was sent"))
        if name is None:
            name = known["name"] if known is not None else record.get("name")
            if not isinstance(name, str) or not name:
                raise CodedValueError("pair_name_needed", "say what this partner is to be called here, with the code: aamio poke pair %s --code DIGITS --name NAME" % record["id"])
        named = next((p for p in self.partners if p["name"] == name), None)
        if named is not None and named["key"] != key:
            raise CodedValueError("pair_name_taken", "%s is in the address book with another key, and a pairing never takes a name from a partner. Give another name" % name)
        near = next((p for p in self.partners if p["key"] != key and p["name"] != name and p["name"].lower() == name.lower()), None)
        if near is not None:
            raise CodedValueError("pair_name_taken", "%s is in the address book with another key, and %s differs from it only in upper and lower case, which would make "
                                  "a send by name a guess. Give another name" % (near["name"], name))
        if named is None and PARTNER_NAME_NEW.fullmatch(name) is None:
            raise CodedValueError("invalid_name", NEW_PARTNER_NAME)
        return name

    def _media_here(self):
        """The media this machine has an enabled transport for, as [(medium, transport)], by transport name. None of
        them is started."""
        try:
            service = self.transport_service()
            return [(one["medium"], one["transport"]) for one in service.media_for_addons()] if service is not None else []
        except Exception as error:
            self._note_trouble("transports", "pair_failed", "The transports of this home could not be read (%s), so the pairing offers the internet alone." % error.__class__.__name__)
            return []

    def poke_pair(self, post_id, code=None, name=None, refuse=False):
        """Become partners with a contact, when both owners want it: the next step of the pairing, or this owner's word.

        post_id is the id of a contact, as poke list shows it: the poke the two met over. Called alone it does the
        step that is due: it asks, when no pairing has begun, joins, when the other side asked, or shows its number
        when theirs has come, and says where the pairing stands. From then both sides show six digits, and each owner
        gets the other side's by a way of their own, side by side or read aloud. code is those digits as the other
        side shows them: when they are the ones this side shows too, that is this owner's yes, and name is what the
        partner is called here. The partner is written only when this owner has said yes, that yes has reached them,
        and the other one's yes has come, with the medium the card named bound when both machines have a transport for
        it. refuse is this owner's no, before a yes. A step from this side that has not reached them goes again first.
        A contact has one pairing: however it ends, a new one needs a new poke.
        """
        if not isinstance(post_id, str) or not post_id or len(post_id) > 256 or _half_pair(post_id):
            raise CodedValueError("invalid_pair", "id is the id of a contact, as poke list shows it under contacts")
        if not isinstance(refuse, bool) or (refuse and (code is not None or name is not None)):
            raise CodedValueError("invalid_pair", "a no is said alone, with no code and no name beside it")
        if code is not None:
            digits = code.replace(" ", "") if isinstance(code, str) else ""
            if PAIR_CODE.fullmatch(digits) is None:
                raise CodedValueError("invalid_pair", "code is the six digits the other side shows")
            code = digits
        if name is not None and code is None:
            raise CodedValueError("invalid_pair", "a name is given with the code: it is what the partner is called here once both of you have said yes")
        if name is not None and (not isinstance(name, str) or PARTNER_NAME.fullmatch(name) is None):
            raise CodedValueError("invalid_name", NEW_PARTNER_NAME)
        with self.lock:
            self._contacts_held()
            self._contacts_require_read()
        self._pairs_finish()
        with self._pair_lock(post_id):
            self._lan_answer_refresh(post_id)
            again = None if refuse else self._pair_deliver_pending(post_id)
            with self.lock:
                record = self._contact_record(post_id)
                if record is None:
                    raise CodedLookupError("contact_not_found", "no live contact with id %s here, so there is nobody to pair with. aamio poke list shows the contacts there are, "
                                           "and one lives for at most an hour" % post_id)
                pair = pair_of(record)
                todo = pair_next(pair)
                key, w = record.get("key"), contact_reply_address(record.get("w"))
                lan = lan_reach(record.get("lan")) if w is None else None
                message, did = None, again or "nothing"
                if todo not in ("done", "over"):
                    if not isinstance(key, str) or not key or (w is None and lan is None):
                        raise CodedValueError("pair_not_open", "poke %s has not been answered yet, so there is nobody to pair with. A read brings the answer in when it has come" % post_id)
                    if not is_pair_id(post_id):
                        raise CodedValueError("pair_not_possible", "the id of this contact is not one a pairing can be made over, so nothing was sent. aamio partner add NAME KEY adds them by hand")
                    self._pair_answer_left(record, post_id)
                if refuse:
                    if pair is None:
                        raise CodedValueError("pair_not_begun", "no pairing has begun with this contact, so there is nothing to say no to")
                    if pair["said"] == "yes" and todo not in ("done", "over"):
                        raise CodedValueError("pair_already_confirmed", "you have said yes in this pairing, and it may already be with them, so a no cannot take it back "
                                              "and nothing was sent. When the pairing is done, aamio partner remove NAME takes them out of your address book")
                    if todo not in ("done", "over"):
                        pair, message = pair_refuse(pair, post_id)
                        did = "said_no"
                elif code is not None:
                    if todo in ("start", "join", "reveal") or (todo == "wait" and pair["said"] is None):
                        raise CodedValueError("pair_no_code", "the six digits are not ready on this side yet, so there is nothing to compare. aamio poke pair %s does the step that is due and says where the pairing stands" % post_id)
                    if todo == "show":
                        if code != pair["code"]:
                            raise CodedValueError("pair_code_differs", "those are not the six digits this side shows, so nothing was said. If they were typed wrong, give them again. If the other side "
                                                  "really shows other digits than this side, somebody may stand between you: aamio poke pair %s --no ends it, and nobody is added" % post_id)
                        chosen = self._pair_name(record, name)
                        offer = pair_offer(record.get("role"), record.get("via"), [medium for medium, _ in self._media_here()])
                        pair, message = pair_confirm(pair, post_id, chosen, offer)
                        did = "said_yes"
                elif todo == "start":
                    pair, message = pair_start(post_id, self.keys.public, key, os.urandom(PAIR_NUMBER_BYTES).hex())
                    did = "asked"
                elif todo == "join":
                    pair, message = pair_join(pair, post_id, os.urandom(PAIR_NUMBER_BYTES).hex())
                    did = "joined"
                elif todo == "reveal":
                    pair, message = pair_reveal(pair, post_id, self.keys.public, key)
                    did = "showed"
                if message is not None:
                    self._pair_keep(record, dict(pair, out={"step": message["step"], "id": None}))
            if message is not None:
                self._pair_send(post_id, key, w, message)
        self._pairs_finish()
        return self._pair_said(post_id, did)

    def poke_pair_name(self, post_id, name=None):
        """What the partner of a pairing would be called here: the name given, else the one the key has in the address
        book, else the card's, held to what a new partner's name is. For a surface that names it to the user before
        the user's word is said."""
        with self.lock:
            record = self._contact_record(post_id)
            if record is None:
                raise CodedLookupError("contact_not_found", "no live contact with id %s here, so there is nobody to pair with" % post_id)
            return self._pair_name(record, name)

    def _pair_said(self, post_id, did):
        """What a poke_pair answers: the contact as it stands, what this call did, and what comes next."""
        with self.lock:
            record = self._contact_record(post_id)
            if record is None:
                return {"contact": None, "did": did, "note": "The contact's time ran out, and its pairing with it. Nobody was added: a new pairing needs a new poke."}
            wall, steady, boot = self._clocks()
            pair = pair_of(record)
            state, entry = self._pair_out(record, post_id) if pair is not None and pair["state"] not in ("done", "over") else ("none", None)
            yes = self._pair_yes(record, post_id)
            shown = contact_summary(record, contact_left(record, wall, steady, boot))
        answer = {"contact": shown, "did": did, "note": pair_said(post_id, shown.get("pair"), yes)}
        out = (pair or {}).get("out") if pair is not None else None
        if isinstance(out, dict) and out.get("over") == "lan" and state in ("sending", "unsent"):
            # The step this side sent last on the local network has not reached them: nothing goes on until it has.
            answer["lan"] = {"marks": [one for one in out.get("tries") or [out.get("id")] if isinstance(one, str)], "status": out.get("status"),
                             "note": ("The last step from this side is in the carrier's outbox and goes again while a transport runs here: aamio poke pair %s waits for "
                                      "its receipt." if state == "sending" else
                                      "The last step from this side has not reached them on the local network. Their aamio has to run there, as aamio serve, aamio "
                                      "read --wait or aamio listen, and aamio poke pair %s sends it again.") % post_id}
        if entry is not None and state in ("retry", "sending", "unsent"):
            # The step this side sent last has not reached them: nothing goes on until it has.
            answer["outbox"] = {"message_id": entry["id"], "outcome": outbox_outcome(entry),
                                "note": "The last step from this side is still being sent, with the proof of work their inbox asks for." if state == "sending" else
                                        "The last step from this side has not reached them. aamio poke pair %s sends it again." % post_id}
        return answer

    def _pair_came(self, channel, entry, sender_key):
        """A verified message that carries a step of a pairing: what it was is put in its place for whoever reads the
        message, and a sealed step from the key its contact is with moves the pairing on. Nothing is sent from here.
        A step that cannot be written down is not taken: ContactsNotKept, and the read stops before the message. The
        caller holds the lock."""
        data = entry["body"].get("data")
        if not isinstance(data, dict) or "aamio_pair" not in data:
            return
        raw = data["aamio_pair"]
        named = raw.get("id") if isinstance(raw, dict) and isinstance(raw.get("id"), str) else None
        step = raw.get("step") if isinstance(raw, dict) and isinstance(raw.get("step"), str) else None

        def put(taken, note):
            data["aamio_pair"] = {"id": named, "step": step, "taken": taken, "note": note}

        message, why = pair_read(raw)
        if message is None:
            return put("not_read", PAIR_PASSED["not_read"] % why)
        if entry.get("encrypted") is not True:
            return put("not_sealed", PAIR_PASSED["not_sealed"])
        if entry.get("replay") or entry.get("replay_unknown"):
            return put("replay", PAIR_PASSED["replay"])
        record = self._contact_record(named)
        if record is None:
            return put("no_contact", PAIR_PASSED["no_contact"])
        if record.get("key") != sender_key:
            return put("not_the_contact", PAIR_PASSED["not_the_contact"])
        before = pair_of(record)
        pair, taken = pair_take(before, named, self.keys.public, sender_key, message)
        if pair is not before:
            had, kept = "pair" in record, record.get("pair")
            record["pair"] = pair
            try:
                self._contacts_keep()
            except Exception as error:
                if had:
                    record["pair"] = kept
                else:
                    record.pop("pair", None)
                raise ContactsNotKept(error) from None
        note = PAIR_TOLD[taken] % {"id": named}
        if taken == "agreed" and self._pair_yes(record, named) != "left":
            note = PAIR_TOLD_WAITING % {"id": named}
        put(taken, note)
        if taken in PAIR_NOTED:
            self._note_trouble("contact " + named, PAIR_NOTED[taken], "Pairing with the contact %s: %s" % (named, note), w=channel.w)

    def _pair_view_most(self, raw):
        """The largest view a step can be handed over as, for the weighing: a read's budget has to hold for what it
        hands over, and the view is put in after the weighing (a review of 12 December 2026)."""
        named = raw.get("id") if isinstance(raw, dict) and isinstance(raw.get("id"), str) else None
        step = raw.get("step") if isinstance(raw, dict) and isinstance(raw.get("step"), str) else None
        why = pair_read(raw)[1] or "not_this_version"
        said = [(taken, text % {"id": named}) for taken, text in PAIR_TOLD.items()] + [("agreed", PAIR_TOLD_WAITING % {"id": named})]
        said += [(taken, text % why if taken == "not_read" else text) for taken, text in PAIR_PASSED.items()]
        views = [{"id": named, "step": step, "taken": taken, "note": note} for taken, note in said]
        return max(views, key=self._json_bytes)

    @staticmethod
    def _json_bytes(value):
        """The bytes of a value as a read hands it over: compact JSON in UTF-8."""
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    def _pairs_finish(self):
        """Write the partner of every pairing both owners have said yes to. Called where nothing is held: when a read
        has ended, and around a poke_pair. What goes wrong costs that pairing its finish for now, and is said."""
        if getattr(self, "home", None) is None:
            return
        try:
            with self.lock:
                held = self._contacts_held()
                if self.__dict__.get("contacts_unread"):
                    return
                due = [one["id"] for one in held if (pair_of(one) or {}).get("state") == "agreed"]
        except Exception as error:
            self._note_trouble("contacts", "pair_failed", "The contacts of this home could not be looked at for pairings to finish (%s)." % error.__class__.__name__)
            return
        for post_id in due:
            try:
                waiting = self._pair_finish(post_id)
            except Exception as error:
                self._note_trouble("contact " + post_id, "pair_not_finished", "Both of you have said yes in the pairing with the contact %s, and the partner could not be written: %s. "
                                   "aamio poke pair %s tries again while the contact lives; aamio partner add NAME KEY adds them by hand." % (post_id, str(error).rstrip("."), post_id))
                continue
            if waiting == "waiting":
                self._note_trouble("contact " + post_id, "pair_not_finished", "Both of you have said yes in the pairing with the contact %s, and yours has not reached them "
                                   "yet: aamio poke pair %s sends it again, and the partner is written when it has." % (post_id, post_id))

    def _pair_finish(self, post_id):
        """The partner of one pairing both owners have said yes to: the key into the address book under the name its
        owner chose, the medium both have bound, and the door that was made for this one invitation taken out. Only
        once this side's yes has reached them: written before, the partner could be on this side only. Done again it
        changes nothing, so a finish that stopped halfway is finished by the next. waiting or sending while this
        side's yes has not reached them, else None."""
        with self._pair_lock(post_id):
            self._pair_lan_refresh(post_id)
            with self.lock:
                record = self._contact_record(post_id)
                pair = pair_of(record)
                if pair is None or pair["state"] != "agreed":
                    return None
                state, entry = self._pair_out(record, post_id)
                if state == "refused":
                    self._pair_unreachable(record, post_id, entry)
                    return None
                if state != "delivered":
                    # Not sent, refused for now, its outcome unknown, or still being sent: written now, the partner
                    # would be on this side only, which the other side never heard a yes from (a review of 12
                    # December 2026, where a yes that failed on the network still had its outbox id).
                    return "sending" if state == "sending" else "waiting"
                pair = pair_of(record)
                key, role, card_via = record["key"], record.get("role"), [one for one in record.get("via") or [] if isinstance(one, str)]
                lan_at = lan_reach(record.get("lan"))
                held = self.partner_by_key(key)
                wanted = pair["name"]
                taken = [p for p in self.partners if p["key"] != key and p["name"].lower() == wanted.lower()]
                if held is not None and taken:
                    # Added by hand since, under a name of the owner's own, while the name said with the yes went to
                    # another partner: the book's name stands.
                    name = held["name"]
                elif taken:
                    raise CodedValueError("pair_name_taken", "%s is now the name of another partner in the address book, so they cannot be written under it" % taken[0]["name"])
                else:
                    # The name was held to the rule when the yes was said, by whichever runtime said it: it is not held to
                    # this runtime's reading of the rule again, which can know fewer letters.
                    name = wanted
                medium = pair_chosen(role, pair["via"], pair["their_via"])
            if held is None or held["name"] != name:
                self.partner_add(name, key, trusted=True)
            bound, unbound = None, None
            if medium is not None:
                transport = next((mine for carried, mine in self._media_here() if carried == medium), None)
                # Where the card said its owner is reached on that medium, for the one who knocked on it. The other
                # side learns where the knocker is from the first envelope that comes over the transport, or, met on the
                # local network, from the place the poke came from, which the contact holds (step 4c of first contact).
                if role == "knocker":
                    address = next((entry for entry in card_via if entry.split(":", 1)[0] == medium and ":" in entry), None)
                else:
                    address = lan_at if medium == "lan" else None
                try:
                    if transport is not None:
                        from . import transports
                        routes = self.transport_service().config.routes(key)
                        if address is not None or not any(route["transport"] == transport for route in routes):
                            transports.bind(self, key, transport, address=address)
                        bound = transport
                except Exception as error:
                    unbound = "%s could not be bound to %s (%s), so messages to them go over the internet: aamio transport bind %s %s binds it by hand." % (
                        name, transport, str(error).rstrip("."), name if self.BARE_NAME.fullmatch(name) else key, transport)
            with self.lock:
                record = self._contact_record(post_id)
                if record is not None:
                    record["pair"] = dict(pair_of(record) or pair, state="done", name=name, bound=bound)
                    self._contacts_write()
            said = "The contact %s is your partner now, as %s in the address book%s." % (
                post_id, name, ", bound to %s: messages to them go over it, and aamio transport unbind takes that back" % bound if bound else "")
            self._note_trouble("contact " + post_id, "pair_done", said + (" " + unbound if unbound else ""))
            if role == "answerer":
                self._doors_once_tidy(post_id)
        return None

    # A door made for one invitation is held for this long after its card has ended: a poke sent with the card just
    # before that lives for up to an hour on the board, and the door is read until none can be left.
    DOOR_ONCE_GRACE = 3600

    def _doors_once_tidy(self, paired=None):
        """Take out the doors that were made for one invitation and have served: the one a pairing was just done
        through, paired being the poke it began with, and every one whose card ended long enough ago that no poke
        sent with it is left on the board. Otherwise such doors would fill the places a listener follows. The poke a
        pairing began with is kept for as long as its contact lives, so its door is found after the poke has ended."""
        if getattr(self, "home", None) is None:
            return
        try:
            through = set()
            if paired is not None:
                kept = self.pokes.record(paired, live=False)
                through = {one.get("address") for one in (kept or {}).get("origins") or [] if isinstance(one, dict) and one.get("address")}
            now = time.time()
            with self.lock:
                due = [one["name"] for one in self.scopes if one.get("made_here") is True and type(one.get("once")) is int
                       and (one["address"] in through or now >= one["once"] + self.DOOR_ONCE_GRACE)]
            for name in due:
                try:
                    self.pokes.set_door(name, False)
                    self.scope_remove(name)
                except CodedLookupError as error:
                    # Taken out meanwhile, by another tidy or by hand: there is nothing left to take out.
                    if getattr(error, "error_code", None) == "unknown_scope":
                        continue
                    raise
                self.log("the door %s was made for one invitation and is taken out: %s" % (name, "a pairing was done through it" if paired is not None else "its card ended over an hour ago"))
        except Exception as error:
            self._note_trouble("pokes", "door_left", "A door made for one invitation could not be taken out (%s: %s). It is read as before; aamio scope remove NAME takes it out by hand."
                               % (error.__class__.__name__, error))

    def _poke_recipient(self, to):
        """(prefix, partner's name or None) for poke send's to: an exact 8-hex prefix, or a partner's name.

        A name that is also another key's prefix is not guessed between, and an unknown name posts nothing."""
        if not isinstance(to, str) or not to:
            raise CodedValueError("invalid_poke", "to is the recipient's exact hash prefix, 8 lowercase hex characters as aamio whoami shows it, or the name of a partner in your address book")
        try:
            partner = self.partner_by_name(to)
        except AmbiguousPartner as error:
            raise CodedValueError("invalid_poke", str(error)) from None
        if partner is not None:
            prefix = key_hash(partner["key"])[:8]
            if CONTACT_PREFIX.fullmatch(to) and to != prefix:
                raise CodedValueError("invalid_poke", "%s is the name of a partner whose prefix is %s, and a prefix of its own, so nothing was posted. Give the prefix you mean" % (to, prefix))
            return prefix, partner["name"]
        if CONTACT_PREFIX.fullmatch(to):
            known = [p["name"] for p in self.partners if key_hash(p["key"])[:8] == to]
            return to, known[0] if len(known) == 1 else None
        raise CodedValueError("invalid_poke", "no partner is called %s here, and it is not an 8 character prefix, so nothing was posted. to is the recipient's exact hash prefix, or the name of a partner in your address book" % to)

    def poke_answer(self, post_id, text):
        """The owner's own first answer to a poke, on the command line or over this home's MCP server.

        A person or an agent answering as this home: no wake and no model are needed, and the words are held to what
        an inbox takes, as every message is. The same one operation as a wake round's answer, so the two never make
        two first answers to one invitation.
        """
        return self._poke_answer_authorized(post_id, text, authority=ContactAuthority.owner())

    def _poke_answer_authorized(self, post_id, text, *, authority):
        """The one first answer to a poke: sealed to the sender's key, signed by ours, to the inbox the poke named.

        One per invitation, whoever makes it and whatever happens around it. It is written to the outbox with the key
        of the action and the digest of its exact words before anything is sent, so a second call with the same words
        returns the same message and its outcome, also after a restart or from another model, and never seals a new
        one; other words are a conflict. A send whose answer was lost is unknown and goes again only as the same
        bytes, with aamio outbox retry. The conversation goes on with ordinary messages to the reply address the
        answer gives.

        authority is a ContactAuthority this home made, never one taken from a model or the network: the owner's
        own, or a wake round's, whose grant is checked before anything is looked up, with the kept poke before the
        answer is made, and just before the bytes leave.
        """
        if not isinstance(authority, ContactAuthority):
            raise TypeError("an answer to a poke is made with the owner's own authority or a wake round's, never without one")
        if not isinstance(post_id, str) or not post_id or len(post_id) > 256 or _half_pair(post_id):
            raise CodedValueError("invalid_answer", "post_id is the id of a poke, as poke list shows it")
        if not isinstance(text, str) or not text.strip():
            raise CodedValueError("invalid_answer", "the answer to a poke is text; the conversation goes on with ordinary messages to the reply address it gives")
        if _half_pair(text):
            # Half of a character has no bytes of its own: the digest of the words would have nothing to be taken
            # over. It ended here as an encoding error with no code, where the Node runtime and aamio-php refuse it.
            raise CodedValueError("invalid_answer", "%s, so nothing was sent" % unfit_text("the answer", "half a pair"))
        if authority.text_max is not None and len(text) > authority.text_max:
            raise CodedValueError("invalid_answer", "a wake round's first answer is at most %d characters, by its owner's policy, so nothing was sent; the conversation goes on with ordinary messages" % authority.text_max)
        authority.admit(post_id)
        action = contact_action_key(self.keys.hash, self._board_identity(), post_id)
        digest = contact_text_digest(text)
        with self._contact_lock(action):
            earlier = self._contact_action(action, post_id)
            if earlier is not None:
                # Before anything is looked up or opened: an answer made earlier has its own kept outcome, also when
                # the poke has expired since. It goes on under the key it was made under, which is another than this
                # process makes when the board had another name then.
                action = earlier.get("action_key") if isinstance(earlier.get("action_key"), str) and earlier.get("action_key") else action
                if earlier.get("request_text_sha256") != digest:
                    raise CodedValueError("contact_conflict", "poke %s has its first answer already, message %s, with other words, so nothing more was sent. Go on with an ordinary message to the reply address that answer gave" % (post_id, earlier.get("id") or earlier.get("message_id")))
                if earlier.get("over") == "lan" and earlier.get("outcome") == "never_sent":
                    # Nothing went on the local network: the same words try once more while the poke lives.
                    again = self.pokes.record(post_id)
                    if again is not None and lan_reach(again.get("reach")):
                        authority.admit(post_id, again)
                        return self._answer_over_lan(post_id, again, text, action, digest)
                return self._contact_outcome(earlier, reused=True)
            record = self.pokes.record(post_id)
            trouble = None
            if record is not None and contact_reply_address(record.get("w")) is None and lan_reach(record.get("reach")):
                # Heard on the local network: answered there, over aamio-lan, and never through the board.
                authority.admit(post_id, record)
                return self._answer_over_lan(post_id, record, text, action, digest)
            if record is not None and contact_reply_address(record.get("w")) is None:
                # A poke an earlier version kept has no reply address, and gets it when the board is read again from 0,
                # once after the upgrade: an answer asked for first reads it too (the release check of 7 December 2026).
                trouble = self.pokes.read_again()
                record = self.pokes.record(post_id)
            if record is None:
                raise CodedLookupError("poke_not_found", "no live poke with id %s here, so nothing was sent. aamio poke list shows the ones there are" % post_id)
            authority.admit(post_id, record)
            w = contact_reply_address(record.get("w"))
            if w is None:
                if trouble:
                    raise CodedValueError("contact_not_available", "poke %s was kept without its reply address, and reading the board again to find it did not finish (%s), so nothing was sent. Ask again: the reading goes on where it stopped" % (post_id, trouble))
                try:
                    back = ". A poke back reaches its sender: aamio poke send --to %s" % key_hash(record["key"])[:8]
                except Exception:
                    back = ""
                raise CodedValueError("contact_not_available", "poke %s has no reply address here, so it cannot be answered as a contact, and nothing was sent: a version from before 0.7.9 kept it and it was not on the board when this home read it again, or the runtime that sent it named none%s" % (post_id, back))
            try:
                # Before the reply inbox is opened. The key on a post is a stranger's, and one can be made that signs,
                # so the board takes the post, and that nothing can be sealed to. The answer ended as a library's
                # error with no code, for the owner and for a wake round alike, with the inbox opened for nothing.
                self.keys.seal(record["key"], b"")
            except Exception as error:
                raise CodedValueError("contact_not_available", "poke %s carries a key that nothing can be sealed to (%s), so it cannot be answered, and nothing was sent" % (post_id, error)) from None
            # The poke's inbox takes writes until the poke ends at the least, since the board keeps no post longer than the
            # inbox behind it. What it has beyond that the service says when it takes the answer.
            remaining = max(0, int(record["expire_at"]) - int(time.time()))
            # The answer's own inbox, opened now for the hour the service gives a thread, whatever this home holds: the
            # knocker writes to it for as long as the contact lasts, and that is never past the knocker's own inbox,
            # which was opened before the poke (a review of 12 December 2026).
            channel = self.ensure_board_inbox(CONTACT_TTL, fresh=True)
            body = {"post": post_id, "reply_to": channel.w, "from": self.keys.hash[:8]}
            body.update(self._conversation(record["key"]))
            body["text"] = text
            envelope = self.keys.seal(record["key"], json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            entry = self._outbox_add(w, record["key"], envelope, body, extra={
                "action_key": action, "action_kind": "contact_reply", "action_fingerprint": contact_fingerprint(record, text),
                "request_text_sha256": digest, "post_id": post_id, "contact_reply_to": channel.w, "contact_reply_expires_at": channel.expire_at,
                "w_seconds_left": remaining})
            if authority.check is not None:
                with self.lock:
                    self.__dict__.setdefault("contact_guards", {})[entry["id"]] = lambda: authority.admit(post_id, record)
            try:
                # A poke is a post, and binds as one.
                conflict = self._bind_posted(w, record["key"])
                # A wake round's work is held to a minute: a round does not wait on a slow gate for ever.
                budget = self._call_budget() if authority.kind == "owner" else WORKER_WORK_BUDGET
                try:
                    status, result = self._deliver(entry, budget=budget)
                except GateStop as stop:
                    if getattr(stop, "contact_revoked", False):
                        # Nothing left for it, so it goes again: the poke can still be answered by whoever may.
                        self._drop_unsent(entry)
                        raise CodedRuntimeError("contact_not_allowed", "%s The poke can still be answered by its owner." % stop.reason) from None
                    status, result = 0, {"stopped": stop.reason}
            finally:
                with self.lock:
                    self.__dict__.get("contact_guards", {}).pop(entry["id"], None)
        archive_error = self._archive_done("board", {"kind": "answered", "at": time.time(), "post": post_id, "w": w, "status": status, "message_id": entry["id"],
                                                     "outcome": entry["status"], "body": body, "contact": action}, "the answer %s" % entry["id"])
        answer = self._contact_outcome(entry, reused=False)
        if isinstance(result, dict) and result.get("stopped"):
            answer["stopped"] = result["stopped"]
        self._say_conflict(answer, conflict)
        # From the moment the answer has left, the two are in contact. A home that holds eight says so beside the
        # outcome, and the answer stands as it went.
        full = self._contact_answered(entry)[1]
        if full is not None:
            answer["contact_note"] = full
        # Beside the outcome, never instead of it: a delivery whose trace or archive could not be written is delivered.
        if entry.get("trace_error"):
            answer["trace_error"] = entry["trace_error"]
        if archive_error is not None:
            answer["archive_error"] = archive_error
        return answer

    def _board_identity(self):
        """The board this home posts to and reads, as its client was given it: part of the key a first answer is kept
        under. The same board under another name gives another key, so an answer is looked for by its poke as well
        (_contact_action)."""
        board = getattr(self.client, "board", None)
        return board if isinstance(board, str) and board else self.host

    def _contact_lock(self, action):
        """One lock for each first answer, held while it is made and sent: never one lock over all of them, and never
        the runtime's own, which a send must not hold across the network."""
        with self.lock:
            return self.__dict__.setdefault("contact_locks", {}).setdefault(action, threading.Lock())

    def _drop_unsent(self, entry):
        """Take out an entry for a first answer that never left, so the poke is not marked answered by it."""
        with self.lock:
            if self.outbox.get(entry["id"]) is entry and not entry.get("posting") and not entry.get("ever_open") and outbox_outcome(entry) == "never_sent":
                del self.outbox[entry["id"]]
        self.save_outbox()

    def _contact_action(self, action, post_id=None):
        """The first answer already made for this action: its outbox entry, or the mark it left when it was forgotten.

        With post_id, also one made for the same poke under another key. The key of the action holds the board's
        address as this process was given it, so a process that was given the same board with its port written out,
        in other letters or under another name made a key of its own, found nothing, and sent a second first answer
        (a review of 14 December 2026). A post id is made from the sender's key and the exact post, so the same id is
        the same invitation wherever it was read. The answer under the exact key comes first, as it always did; then
        an entry in the outbox, then a mark, the one made first of several.
        """
        def first(found):
            return min(found, key=lambda one: (one["created_at"] if type(one.get("created_at")) in (int, float) else float("inf"),
                                               str(one.get("id") or one.get("action_key") or "")))

        with self.lock:
            for entry in self.outbox.values():
                if entry.get("action_key") == action:
                    return entry
            kept = self.effects.get(action)
            if isinstance(kept, dict) and kept.get("action_kind") == "contact_reply":
                return kept
            if not isinstance(post_id, str) or not post_id:
                return None
            for held in (self.outbox, self.effects):
                same = [one for one in held.values() if isinstance(one, dict) and one.get("action_kind") == "contact_reply" and one.get("post_id") == post_id]
                if same:
                    return first(same)
        return None

    def _contact_outcome(self, entry, reused):
        message_id = entry.get("id") if "envelope" in entry else entry.get("message_id")
        outcome = outbox_outcome(entry) if "envelope" in entry else entry.get("outcome")
        answer = {"post_id": entry.get("post_id"), "action_id": entry.get("action_key"), "message_id": message_id, "outcome": outcome,
                  "reply_to": entry.get("contact_reply_to"), "reused": reused}
        if entry.get("contact_reply_expires_at"):
            # How long the conversation can go on at reply_to before a new address is needed.
            answer["reply_to_expires_at"] = entry["contact_reply_expires_at"]
        if entry.get("over") == "lan":
            # A first answer on the local network: its mark is all there is, and the carrier kept its bytes.
            answer.update(over="lan", reach=entry.get("reach"))
            answer["note"] = {
                "delivered": "Delivered over the local network, with the other machine's receipt, which is not the same as read. An answer comes over the local network, and read shows it.",
                "unknown": "Handed to the local network without a receipt yet, so whether it arrived is unknown; the transport tries the same bytes again while it runs. A new answer is never sealed for this poke.",
                "never_sent": "It did not go: the other machine did not answer on the local network. The same words again try once more while the poke lives; other words are refused.",
                "attempted": "This home stopped while the answer was being sent, so whether it went is unknown. It is not made again; a new answer is never sealed for this poke.",
            }.get(outcome, "")
            return answer
        if "envelope" not in entry and outcome in ("unknown", "attempted", "never_sent"):
            # A mark: its entry was forgotten, so outbox retry has nothing to send again.
            answer["note"] = ("Its entry was forgotten with aamio outbox forget, so it is not sent again%s; a new answer is never sealed for this "
                              "poke." % ("" if outcome == "never_sent" else ", and whether it arrived is unknown"))
        elif outcome in ("unknown", "attempted"):
            answer["note"] = "Whether it arrived is unknown. aamio outbox retry --id %s sends the same bytes again; a new answer is never sealed for this poke." % message_id
        elif outcome == "never_sent":
            answer["note"] = "It has not left this machine. aamio outbox retry --id %s sends it; a new answer is never sealed for this poke." % message_id
        elif outcome == "delivered":
            answer["note"] = "Delivered to the sender's inbox, which is not the same as read. A reply comes to your board inbox at reply_to, and read shows it."
        elif outcome == "refused":
            answer["note"] = ("The sender's inbox %s, so it was not stored there. This poke keeps its first answer as it was."
                              % ("has closed or expired" if entry.get("last_status") == 410 else "refused it"))
        return answer

    def pokes_taken(self):
        """The pokes the listener kept and nobody was told of yet, each once, for a read to carry.

        A read asks the board nothing for them: in serve the listener keeps them as they come, and a read on the
        command line, with no listener, carries what aamio poke list or an earlier serve kept. A fault is said, and
        never breaks the read.
        """
        if getattr(self, "home", None) is None:
            # A runtime with no home, as one a test builds by hand, keeps no pokes.
            return []
        try:
            return self.pokes.taken()
        except Exception as error:
            self._note_trouble("pokes", "stopped", "the pokes could not be read: %s: %s" % (error.__class__.__name__, error))
            return []

    def read(self, wait=0, limit=50, max_bytes=None):
        """Messages the listener has received and nobody has read yet.

        The channels it reads one by one are one read for the archive: it is
        tidied before the first, and not again until this returns.
        """
        with self._outer_read():
            collected = self._read_held(wait, limit, max_bytes)
        # A pairing both owners have said yes to is written here, when the read holds nothing any more, so what it did
        # is in the attention this read is followed by.
        self._pairs_finish()
        return collected

    def _read_held(self, wait, limit, max_bytes):
        """read, as one read for the archive."""
        if self.listener is None:
            # No background listener: poll directly. What came over a transport
            # is read too, and while this waits the transports run (B2). With a
            # transport the inbox is one way among others, so an inbox that
            # cannot be reached is said, and the rest is read.
            carried_service = self._carried_service()
            collected = []
            online = True
            # What came over a transport is on this machine already, so its byte budget is kept here, for each
            # transport as for each channel: what this read has handed over of each so far, across its waits.
            carried_budget = {"max_bytes": max_bytes, "used": {}, "taken": {}, "full": []}
            if carried_service is not None:
                if wait:
                    carried_service.start(background=True)
                self._carried_take(self._carried_ready(self._carried_entries(carried_service)), collected, limit, carried_budget)
                try:
                    self.ensure_inbox()
                    self.publish_presence()
                except (RuntimeError, OSError) as error:
                    online = False
                    self._note_trouble("inbox", "unreachable", "the inbox could not be reached: %s. What came over a transport is read all the same; nothing on the service was." % str(error).rstrip("."))
            else:
                self.ensure_inbox()
                self.publish_presence()
            left_waiting = 0
            held_back = []
            held_here = []
            at_limit = []
            not_asked = []
            not_asked_after = []
            budget = {} if max_bytes is None else {"max_bytes": max_bytes}

            def ask(channel, seconds, passed_over):
                """One channel asked, for what this call still has room for; how it answered, or None."""
                nonlocal left_waiting
                # A channel is only asked for what this call still has room
                # for. poll moves the cursor and saves it before the caller
                # sees a message, so whatever was fetched beyond the limit and
                # cut off here afterwards was past the cursor and never came
                # back: 60 waiting, 50 handed over, the last ten gone.
                room = limit - len(collected)
                if room <= 0:
                    passed_over.append(channel.label)
                    return None
                try:
                    state, entries = self.poll(channel, seconds, room, **budget)
                except Exception as error:
                    self._note(channel, "unread", "this channel could not be read: %s. Messages from the other channels are still returned." % error.__class__.__name__)
                    return None
                collected.extend(entries)
                left_waiting += channel.left_waiting

                if channel.stopped_at_budget:
                    held_here.append(channel.label)
                elif channel.more_at_service:
                    (at_limit if channel.more_at_limit else held_back).append(channel.label)

                return state

            # Every channel is asked at once before anything waits, so mail
            # already waiting on any of them comes now. The wait used to go to
            # the first channel before the others were asked, and a reply
            # waiting on a private thread sat behind a quiet inbox for the
            # whole wait, until 30 September 2026.
            answered = []
            for channel in (list(self.channels.values()) if online else []):
                # A channel that answered 410 or nothing at all never gets the
                # wait: it used to eat it, so a read with wait 25 came back at
                # once and the inbox was only ever asked with wait 0. A gone
                # one does: the service holds a read of a missing thread for a
                # write.
                if ask(channel, 0, not_asked) in ("ok", "gone"):
                    answered.append(channel)
            again = self._inbox_again() if online else None
            if again is not None:
                answered.append(again)

            # Only when nothing was waiting anywhere does the read wait. With one
            # channel it waits on that one. With more, every channel is waited
            # on at once, so a reply on any of them ends the wait, and then each
            # is asked again with no wait, through ask, which alone moves a
            # cursor. Until 17 December 2026 only the first channel waited, and a
            # reply on a private thread came at the end of the inbox's wait.
            if not collected and wait and carried_service is not None:
                self._wait_with_transports(carried_service, collected, limit, int(wait), answered, ask, not_asked_after, carried_budget)
            elif not collected and wait and answered:
                if len(answered) == 1:
                    ask(answered[0], wait, not_asked_after)
                else:
                    # No longer than the read with one channel waits, which the client holds to 25 seconds: a wait
                    # of 120 over MCP waited 120 seconds with two channels and 25 with one.
                    self._wake_on_any(answered, max(0, min(int(wait), self.READ_WAIT_MOST)), max_bytes=max_bytes)
                    for channel in answered:
                        ask(channel, 0, not_asked_after)
            if online and wait:
                # Lost while this read waited.
                self._inbox_again()

            # One note for the read, under one key: a second note under the
            # same key used to replace the first, so a read that met both its
            # limit and a byte budget said only one of them.
            budget_said = None
            if held_back:
                held = ", ".join(dict.fromkeys(held_back))
                budget_said = ("the service had more waiting on %s than the byte budget this read asked for, so it sent what fits and kept the rest. Read again for it: the cursor stands at the last message handed over." % held
                               if max_bytes is not None else
                               "the service says it has more waiting on %s than it sent. Nothing was passed over: the cursor stands at the last message handed over, so read again for the rest." % held)

            limit_said = None
            if left_waiting or not_asked or not_asked_after or at_limit:
                # Nothing is lost, and the caller still has to hear it: a read
                # that stopped at its limit is not a read of everything.
                limit_said = "this read stopped at its limit of %d message(s). %s Nothing was passed over: every cursor stands at the last message this read dealt with, so read again for the rest." % (
                    limit,
                    " ".join(part for part in (
                        "The service has more waiting on %s." % ", ".join(dict.fromkeys(at_limit)) if at_limit else "",
                        "%d more that the service had already returned were left where they are." % left_waiting if left_waiting else "",
                        "%d channel(s) were not asked this time: %s." % (len(not_asked), ", ".join(not_asked)) if not_asked else "",
                        "%d channel(s) were asked before the wait and not after it: %s." % (len(not_asked_after), ", ".join(not_asked_after)) if not_asked_after else "",
                    ) if part),
                )

            here_said = None
            if held_here:
                here_said = "this read stopped at the byte budget it asked for on %s, %d bytes of messages as they are handed over here, and left the rest at the service. Nothing was passed over: the cursor stands at the last message handed over, so read again for the rest." % (", ".join(dict.fromkeys(held_here)), max_bytes)

            said = [part for part in (limit_said, budget_said, here_said) if part]
            if said:
                self._note_trouble("read", "more", " ".join([said[0]] + [part[0].upper() + part[1:] for part in said[1:]]))
            collected.sort(key=arrival)
            self._carried_handed_over(collected)
            return collected
        # With a listener running, the messages are already here: it fetched them
        # on its own polls, which belong to every caller and cannot take one
        # caller's budget without shortening somebody else's stream. So here the
        # budget bounds the answer rather than the transfer. It was neither until
        # now: max_bytes was taken, carried down two calls, and dropped, in the
        # one mode the MCP server actually runs in.
        collected = []
        # The budget is per channel, as aamio_read says and as a read on request
        # keeps it: it used to be one budget for the whole answer (a review of 10
        # November 2026). A channel whose budget is reached keeps what else came
        # on it, in the order it came, for the next read; the others go on.
        used = {}
        taken = {}
        full = []
        held = []
        deadline = time.time() + max(0, int(wait))
        oversized = None

        # What an earlier read could not fit waits here, in front of the queue and
        # in the order it arrived. It used to go back on the end of the queue, so
        # four messages read with a small budget came back 1, then 3, 2, 4: the one
        # that did not fit had been put behind two nobody had looked at yet. Once a
        # message is on this machine its order is the only order the caller sees.
        #
        # From here until this returns no tidying runs, so what each message
        # says of the archive as it is weighed and handed over is so when it is:
        # this read tidied before it began, and what that took is said on the
        # messages that were waiting (the sixth release check of 14 November
        # 2026).
        self._giving_receipts()
        with self.lock:
            waiting = list(getattr(self, "held_back", []))
            self.held_back = []

        while len(collected) < limit:
            if waiting:
                entry = waiting.pop(0)
            else:
                remaining = deadline - time.time()

                try:
                    entry = self.inbound.get(timeout=max(0.0, remaining) if not collected else 0.05)
                except queue.Empty:
                    if collected or remaining <= 0:
                        break

                    continue

            # Nothing from a key that has left the address book is handed over
            # from an inbox that named it, whatever fetched it: a message that
            # sat in the queue before the partner was removed is not either,
            # and that is said.
            if self._withheld_since(entry):
                self._release_receipt(entry)
                continue
            if entry.get("mark") is not None:
                partner = self.partner_by_key(entry["from_key"]) is not None
                if not partner and entry["from_key"] not in self.lan_routes_now():
                    self._carried_withheld(entry)
                    continue
                if (not partner or _contact_step_in(entry)) and not self._carried_contact(entry):
                    # contacts.json could not be written: the message waits, first, for the next read, and nothing after
                    # it goes before it. The transport offered it once and does not again, so it is never let go here.
                    waiting.insert(0, entry)
                    break

            if max_bytes is not None:
                where = entry.get("w") or entry.get("channel")
                if where in full:
                    held.append(entry)
                    continue

                weight = len(json.dumps(entry, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

                # Whole messages, as the service does it.
                if taken.get(where) and used.get(where, 0) + weight > max_bytes:
                    full.append(where)
                    held.append(entry)
                    continue

                # One message larger than the whole budget is handed over rather
                # than held for ever: it is already here, and a queue that quietly
                # keeps a message is the fault this is here to fix. The caller is
                # told, because 2054 bytes arriving on a budget of 512 with nothing
                # said reads as a budget that does not work.
                if not taken.get(where) and weight > max_bytes:
                    # Not too_large: that is the service's word for a message that
                    # did not come and is still there. This one came. Under one name
                    # a reader cannot tell which happened, and the two call for
                    # opposite actions.
                    self._note_trouble(
                        "read",
                        "over_budget",
                        "message %s is %d bytes, larger than the whole budget of %d this read asked for. It was already on this machine, so it is handed over rather than held back for ever, and this read is over budget by design." % (entry.get("seq"), weight, max_bytes),
                    )

                used[where] = used.get(where, 0) + weight
                taken[where] = taken.get(where, 0) + 1

            self._release_receipt(entry)
            collected.append(entry)

        if held or waiting:
            with self.lock:
                self.held_back = held + waiting + list(getattr(self, "held_back", []))

        if held:
            labels = ", ".join(dict.fromkeys(entry.get("channel") or entry.get("w") for entry in held))
            self._note_trouble("read", "more", "this read stopped at the byte budget it asked for on %s, %d bytes of messages per channel. The rest is here in the order it arrived and the next read hands it over; nothing was dropped and nothing changed places." % (labels, max_bytes))

        collected.sort(key=arrival)
        self._carried_handed_over(collected)
        return collected

    # ---------------------------------------------------------- receipt --

    def receipt(self, label="inbox", anchor=False):
        channel = self.channels.get(label)
        if channel is None:
            raise CodedValueError("unknown_channel", "no such channel: " + label)
        status, data = self.client.receipt(channel.w, channel.read_key)
        if status != 200:
            raise CodedRuntimeError("receipt_failed", "receipt failed: %s %s" % (status, data))
        # Checked as a receipt for this channel before anything is compared,
        # signed or anchored: one for another address, and one that counted
        # seven messages and listed one, were signed with root_adds_up true (a
        # review of 10 November 2026).
        fault = receipt_fault(data, channel.w)
        if fault is not None:
            raise CodedRuntimeError("receipt_failed", "receipt failed: the service's answer is not a receipt for this channel: %s. Nothing was compared, signed or anchored." % fault)
        # Two different checks, and they used to be reported as one.
        #
        # The receipt's own arithmetic can always be checked: hash the lines it
        # itself lists and see whether that is the root it claims. That catches
        # a receipt that does not add up, and it needs nothing from us.
        #
        # Whether it agrees with what we saw is a stronger claim, and one we
        # can make when we hold every message it counts; fewer receipt lines
        # than observed messages is a mismatch too. Observations include
        # kept-out messages but live only in this process, so `aamio-listen
        # receipt` holds none of them and the old field said False: a good
        # receipt reported as a mismatch, which is the one thing a proof must
        # never do. It says None now, with the count, so "not compared" cannot
        # be read as "did not match".
        # What this process read counts only for the thread it was read on. After
        # the service restarted, a new thread at the same address was compared
        # with what was read of the old one, and its signer named as checked
        # here (a review of 10 November 2026).
        with channel.lock:
            if isinstance(data.get("instance"), str) and channel.observed_instance is not None:
                same_thread = channel.observed_instance == data["instance"]
            else:
                same_thread = (channel.observed_created_at is not None and channel.observed_created_at == data["created_at"]
                               and (not _whole(channel.observed_expire_at) or channel.observed_expire_at == data["expire_at"]))
            earlier = {"instance": channel.observed_instance, "created_at": channel.observed_created_at, "expire_at": channel.observed_expire_at} if channel.observed and not same_thread else None
            entries = sorted(channel.observed.values(), key=lambda e: e["seq"]) if same_thread else []
        held = len(entries)
        line = "%d\t%d\t%s\t%s\n"
        listed = "".join(line % (m["seq"], m["at"], m["sha256"], m.get("from") or "-") for m in (data.get("messages") or []))
        ours = "".join(line % (e["seq"], e["at"], e["sha256"], e.get("from") or "-") for e in entries)
        comparable = held == data["count"]
        # A signer is named only for a row this process checked and the receipt
        # lists as it was read: the same seq, time, hash and signer. A row read on
        # a thread the fields cannot tell from this one is not taken for it (a
        # review of 10 November 2026).
        listed_by_seq = {m["seq"]: m for m in data["messages"]}

        def as_listed(e):
            m = listed_by_seq.get(e["seq"])
            return m is not None and m["at"] == e["at"] and m["sha256"] == e["sha256"] and (m.get("from") or None) == (e.get("from") or None)

        verified_keys = {e.get("from_key") for e in entries if e.get("verified") and isinstance(e.get("from_key"), str) and as_listed(e)}
        claimed_keys = data.get("keys", [])
        unverified_keys = [key for key in claimed_keys if not isinstance(key, str) or key not in verified_keys]
        # Sign what we took, so partners can exchange receipts and compare
        # without trusting the network's word alone.
        attestation = "aamio-receipt-v1\n%s\n%s\n%d\n%d" % (channel.w, data["root"], data["count"], data.get("issued_at", 0))
        result = {"label": label, "w": channel.w, "root": data["root"], "commitment": data.get("commitment"), "count": data["count"], "keys": [(self.name_for_key(k) or k) if isinstance(k, str) and k in verified_keys else k for k in claimed_keys], "keys_unverified_count": len(unverified_keys), "keys_service_claim_only": unverified_keys, "root_adds_up": sha256hex(listed) == data["root"], "held_locally": held, "local_root_matches": (sha256hex(ours) == data["root"]) if comparable else (False if held > data["count"] else None), "signed_by": self.keys.public, "signature": self.keys.sign(attestation), "signed_text": attestation, "receipt": data}

        if comparable:
            local = {entry["seq"]: entry for entry in entries}
            differences = []
            for message in data.get("messages") or []:
                observed = local.get(message["seq"])
                fields = [field for field in ("at", "sha256", "from") if observed is None or observed.get(field) != message.get(field)]
                if fields:
                    differences.append({"seq": message["seq"], "fields": fields})
            result["local_differences"] = differences
            result["signers_not_verified_locally"] = [entry["seq"] for entry in entries if entry.get("from") and not entry.get("verified")]

        if held > data["count"]:
            result["local_check"] = "Mismatch: the receipt counts fewer messages than this process read. The thread was replaced or the service lost messages."
        elif not comparable:
            result["local_check"] = (
                "Not compared: this process holds %d of the %d messages the receipt counts, so a local root would differ for a reason that is not the receipt's." % (held, data["count"])
                + (" What this process read at this address was on another thread, %s; this receipt is for %s, so none of that counts here." % (_which_thread(earlier), _which_thread(data)) if earlier is not None else "")
                + " root_adds_up checks only the receipt's arithmetic; our signature records what was fetched, not that its claims are true. For the independent check, take the receipt in the process that read the messages."
            )
        if anchor:
            idem = sha256hex("aamio-listen:%s:%s" % (self.keys.hash, data["root"]))[:32]
            status, proof = self.client.anchor(data["root"], idem)
            # A proof is a 200 with a proof_id from a tool that did not answer with an error.
            # A proof_id of blanks names no proof (a review of 10 November 2026).
            if status == 200 and isinstance(proof, dict) and isinstance(proof.get("proof_id"), str) and proof["proof_id"].strip() and not proof.get("tool_error"):
                result["anchor"] = proof
            else:
                result["anchor"] = {"error": status, "detail": proof.get("detail") if isinstance(proof, dict) and proof.get("tool_error") else proof}
        # Taken, and anchored when that was asked: a record of it that cannot
        # be written is said beside it.
        archive_error = self._archive_done(label, {"kind": "receipt", "at": time.time(), "result": dict(result)}, "the receipt for %s" % label)
        if archive_error is not None:
            result["archive_error"] = archive_error
        return result

    def close(self):
        """Stops the listener, saves what it holds and lets go of the home, once."""
        if getattr(self, "closed", False):
            return
        self.closed = True
        self.stop.set()
        self._stop_transports()
        self._wait_for_threads()
        try:
            self.save_state()
            self.save_outbox()
        finally:
            self._let_go()
            self._release_lock()

    def _wait_for_threads(self):
        """A moment for the threads to finish what they hold, and no longer."""
        wake = self.__dict__.get("_wake_service")
        if wake is not None:
            wake.close()
        until = time.time() + self.CLOSE_WAIT
        threads = [channel.poller for channel in list(getattr(self, "channels", {}).values()) if channel.poller is not None]
        if getattr(self, "listener", None) is not None:
            threads.append(self.listener)
        # The poke listener as well: left out, it could still be on the network
        # when the process ends, and a daemon thread that comes back from there
        # at shutdown can take the interpreter down with it.
        if self.__dict__.get("poke_listener") is not None:
            threads.append(self.poke_listener)
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(max(0.0, until - time.time()))

    def _let_go(self):
        """From here on this runtime writes nothing: the home may be another process's."""
        # The local status says stopped while the home is still this process's, never after.
        monitor = self.__dict__.get("_local_monitor")
        if monitor is not None:
            try:
                monitor.close()
            except Exception:
                # An observer that cannot say goodbye never keeps the home taken: whatever it raised, the home is
                # let go of, and its lock after it (a review of 14 December 2026).
                pass
        with getattr(self, "lock", None) or threading.RLock():
            self.home_released = True

    def release(self):
        """Lets go of the home without saving, for a command that saved what it changed as it went."""
        try:
            wake = self.__dict__.get("_wake_service")
            if wake is not None:
                wake.close()
            self._stop_transports()
        finally:
            self._let_go()
            self._release_lock()

    # ------------------------------------------------------- transports --
    #
    # A partner bound to a transport (aamio transport bind) is reached over it,
    # and over nothing else: transports.py has the profiles, the bindings and
    # the service. Only the owner of the home runs a transport (B2), and a
    # runtime is the owner while it lives: serve starts them with the listener,
    # and a send or a read that waits starts them for as long as it runs.

    # How long a read on the command line waits on the inbox at a time, while
    # transports run beside it: what comes over one is not held behind the wait.
    CARRIED_SLICE = 5
    # How long a read that waits on several channels at once asks the service
    # to hold one of them at a time. When one channel wakes the read, the waits
    # on the others are let go: a wait the service still holds for a client
    # that has gone keeps its place there, eight per thread, until its time is
    # up, and a thread here lives as long. Five seconds bounds both.
    WAKE_STEP = 5
    # The longest a read without a transport waits, as the client holds one channel's wait to it.
    READ_WAIT_MOST = 25
    CARRIED_NOTES = {
        "confirmed": "The partner's aamio took it in over %(via)s and said so with a receipt.",
        "handed_over": "Every frame went out over %(via)s, and no receipt came within %(wait)d seconds. It is sent again with the same bytes while an aamio owns this home, and aamio transport list says how it ends.",
        "queued": "It waits in the outbox for room on %(via)s, and goes while an aamio owns this home. aamio transport list says how it ends.",
        "unknown": "No receipt came over %(via)s and its tries are used, so it may or may not have arrived. It is not sent again.",
        # Ended by a receipt of kind 3 or 4 over the transport (contract 3, A7.1): the status is unknown, and the note says why.
        "not_stored": "The partner's aamio said over %(via)s that it did not store it and never will: the session had expired there, "
                      "after a restart or past its lifetime. It is not sent again; send it again as a new message.",
        "session_unknown": "The partner's aamio said over %(via)s that it no longer knows the session this went in, so it may or may not "
                           "have arrived before it lost the session. It is not sent again, and the next message goes in a new session.",
        "session_unknown_other": "A receipt for another message in the same session said over %(via)s that the partner's aamio no longer "
                                 "knows the session, so this one may or may not have arrived before it lost it. It is not sent again, and "
                                 "the next message goes in a new session.",
    }

    def transport_service(self):
        """The transports of this home (transports.py), made at first use; None for a runtime built without a home, as a test or a wrapper may build one."""
        service = self.__dict__.get("transport_service_")
        if service is None:
            if not isinstance(self.__dict__.get("home"), str) or "keys" not in self.__dict__:
                return None
            from .transports import Service

            with self.__dict__.get("lock") or threading.RLock():
                service = self.__dict__.setdefault("transport_service_", Service(self))
                if getattr(self, "closed", False) and not service.stopped:
                    # Made first after the runtime let go of its home: stopped from the start, so a lookup through it
                    # starts nothing in a home another runtime may own now (a review of 20 November 2026).
                    service.stop()
        return service

    def _bound_partner(self, to):
        """The partner to names when a transport is bound to it, or None.

        A write address is a thread at the service, and goes there as before.
        transport_config_unreadable when the bindings cannot be read: which
        partners go over a transport is not known then, so nothing is sent.
        """
        if isinstance(to, str) and re.fullmatch(r"[a-z2-7]{20}", to):
            return None
        service = self.transport_service()
        if service is None:
            return None
        partner = self.partner_by_key(to) if is_key(str(to)) else self.partner_by_name(to)
        if partner is None:
            return None
        return partner if service.config.routes(partner["key"]) else None

    def _send_carried(self, partner, text, data, answers, archived_data=None, *, local_send_until=None):
        """A message to a partner bound to a transport: the body HTTPS carries, without reply_to, and sealed by the carrier.

        archived_data stands in for data in the archive, as it does over HTTPS:
        a scope shared this way left its key in the archive of the one who
        shared it (the follow-up check of 15 November 2026).
        """
        body = {"from": self.keys.hash[:8]}
        if text is not None:
            body["text"] = str(text)
        if data is not None:
            body["data"] = data
        body.update(self._conversation(partner["key"], answers))
        content = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        from .transports import WAIT_DEFAULT

        budget = getattr(self, "work_budget", None)
        wait = WAIT_DEFAULT if budget is None else max(1, min(WAIT_DEFAULT, int(budget)))
        # Without a work budget, as on the command line, a send waits as long as the medium needs: over sound, minutes.
        local = {} if local_send_until is None else {"local_send_until": local_send_until}
        result = self.transport_service().send(unb64url(partner["key"]), content, wait=wait, stretch=budget is None, **local)
        # The sha256 is of the envelope the transport carries: what their
        # runtime reads it under and names as seen, as the sha256 of a send
        # over HTTPS is what the service stored.
        sent = {"to": partner["name"]}
        sent.update((field, result[field]) for field in ("via", "profile", "mark", "sha256", "status"))
        why = result.get("ended") if result["status"] == "unknown" else None
        # Why it ended, in a field a program reads beside the note a person reads, when a receipt of kind 3 or 4 ended it
        # (A7.1). Only the note said it until the request of 29 November 2026, so a program that would send again after
        # kind 3 and hold after kind 4 had to compare texts.
        if why is not None:
            sent["ended"] = why
        sent["note"] = self.CARRIED_NOTES[why or result["status"]] % {"via": result["via"], "wait": result.get("waited", wait)}
        archive_error = self._archive_sent({"kind": "sent", "at": time.time(), "to": partner["name"], "via": result["via"], "profile": result["profile"],
                                            "mark": result["mark"], "status": result["status"],
                                            "body": body if archived_data is None else dict(body, data=archived_data)})
        if archive_error is not None:
            sent["archive_error"] = archive_error
        self._trace_safely("sent", self._trace_carried, partner["key"], result, body, on=sent)
        return sent

    def _start_transports(self):
        """With the listener: the transports bound to partners run, and what comes over them goes where read takes it."""
        try:
            service = self.transport_service()
            # Also with nothing bound: what came over a transport before the last unbind is still to be read.
            if service is not None and (service.bound() or service.has_pending()):
                service.start(background=True, offer=self._offer_carried)
            self._transport_start_failed = False
        except Exception as error:
            # For the local status: transports that could not be started are an observation that failed, not zero.
            self._transport_start_failed = True
            self._note_trouble("transports", "not_started", "the transports could not be started: %s: %s. Nothing goes over them in this process, and partners bound to them are not sent to." % (error.__class__.__name__, error))

    def _stop_transports(self):
        """What the carriers have queued goes out for a moment, and then the transports stop (B2)."""
        service = self.__dict__.get("transport_service_")
        if service is None:
            return
        try:
            service.drain()
        finally:
            service.stop()

    def _carried_service(self):
        """The transport service when a partner is bound to a transport or something that came over one waits to be
        read, else None; a binding file or a carrier state that cannot be read is said.

        What has come is read whatever is bound now: asked only whether a
        partner was bound, a message that came before the last unbind was not
        read, while unbind said it still would be (the follow-up check of 15
        November 2026).
        """
        service = self.transport_service()
        if service is None:
            return None
        try:
            bound = service.bound()
        except RuntimeError as error:
            self._note_trouble("transports", "unreadable", "%s. What came over a transport waits in the home until then." % error)
            return None
        try:
            return service if bound or service.has_pending() else None
        except CARRY_ERRORS as error:
            self._note_trouble("transports", "carry_unreadable", "%s. What came over a transport waits in the home until then." % error)
            return None

    def _carried_entries(self, service, skip=()):
        """What came over a transport, as read hands it over: archived is said when it is handed over.

        A carrier state closed after a write that failed answers nothing from
        memory: said, and the rest of the read goes on.
        """
        try:
            entries = service.entries(skip)
        except CARRY_ERRORS as error:
            self._note_trouble("transports", "carry_unreadable", "%s. What came over a transport waits in the home until then." % error)
            return []
        for entry in entries:
            entry["archived"] = False
            if not self.archive_enabled:
                entry["archive_off"] = True
        return entries

    def _carried_scope(self, entry, weigh=False):
        """A scope in a message that came over a transport, taken as one over HTTPS is: kept when it came sealed from a
        partner in the address book, and its key out of the message either way, before the message is weighed, shown or
        archived. Once for each entry: what it leaves in the message is no share to take again."""
        with self.lock:
            self._take_scope_share(entry, apply=self.partner_by_key(entry["from_key"]) is not None, weigh=weigh)

    def _carried_weight(self, entry):
        """The bytes of a carried message as this read would hand it over, on a copy and keeping nothing: the listener's measure."""
        shown = copy.deepcopy(entry)
        self._carried_scope(shown, weigh=True)
        return len(json.dumps(shown, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    def _carried_take(self, ready, collected, limit, budget):
        """Carried messages into a read's answer in the order they came, within its limit and its byte budget for each transport.

        Only what goes into the answer is taken; the rest stays in the home for
        the next read. Whole messages: one that is larger than the whole budget
        and first on its transport is handed over on its own and said, as a
        message already on this machine is everywhere else, rather than kept
        back for ever. Three messages of 600 characters came whole on a budget
        of 512, and nothing said so (the follow-up check of 15 November 2026).
        """
        max_bytes, used, taken, full = budget["max_bytes"], budget["used"], budget["taken"], budget["full"]
        past_limit = 0
        for entry in ready:
            where = entry["channel"]
            if len(collected) >= limit:
                past_limit += 1
                continue
            if max_bytes is not None:
                if where in full:
                    continue
                weight = self._carried_weight(entry)
                if taken.get(where) and used.get(where, 0) + weight > max_bytes:
                    full.append(where)
                    continue
                if not taken.get(where) and weight > max_bytes:
                    self._note_trouble(where, "over_budget", "a message that came over %s is %d bytes as handed over here, larger than the whole byte budget of %d this read asked for. It was already on this machine, so it is handed over on its own rather than kept back for ever, and this read is over its budget on purpose." % (where, weight, max_bytes))
                used[where] = used.get(where, 0) + weight
                taken[where] = taken.get(where, 0) + 1
            self._carried_scope(entry)
            collected.append(entry)
        if past_limit:
            self._note_trouble("read", "more_carried", "%d more that came over a transport wait for the next read, in the order they came." % past_limit)
        if full:
            self._note_trouble("read", "more_carried_bytes", "this read stopped at the byte budget it asked for on %s, %d bytes of messages for each transport. The rest waits in the home in the order it came, and the next read hands it over; nothing was dropped." % (", ".join(dict.fromkeys(full)), max_bytes))

    def _offer_carried(self, entry):
        """For the listener's read: a message that came over a transport, in the queue the read takes from, with a scope
        in it taken as the listener takes one over HTTPS: before the message waits where a read weighs it."""
        self._carried_scope(entry)
        entry["archived"] = False
        if not self.archive_enabled:
            entry["archive_off"] = True
        self.inbound.put(entry)

    def _carried_ready(self, entries):
        """What may be handed over: a message from a key that has left the address book is not, and that is said. One
        from a live contact on the local network is, and opens the contact or moves its pairing as one over the service
        does; one whose contact could not be written down waits for the next read."""
        ready = []
        for entry in entries:
            if self.partner_by_key(entry["from_key"]) is not None:
                if not _contact_step_in(entry) or self._carried_contact(entry):
                    ready.append(entry)
            elif entry["from_key"] in self.lan_routes_now():
                if self._carried_contact(entry):
                    ready.append(entry)
            else:
                # The key of a scope in it comes out before it goes to the archive, and nothing is kept from it.
                self._carried_scope(entry)
                self._carried_withheld(entry)
        return ready

    def _carried_contact(self, entry):
        """A message from a live contact that came over the transport that carries lan: looked at as one over the
        service is, for the contact it opens and the pairing it moves. False when contacts.json could not be written,
        and the message waits."""
        place = SimpleNamespace(label=entry.get("channel") or "lan", w=None)
        if not isinstance(entry.get("body"), dict):
            return True
        with self.lock:
            return self._contact_safely(place, entry, entry["from_key"])

    def _carried_withheld(self, entry):
        """A message that came over a transport from a key no longer in the address book: archived when the archive is kept, and not handed over."""
        archived = self._archive_carried(entry)
        try:
            self.transport_service().taken([entry["mark"]])
        except Exception as error:
            self.log("transports: %s could not be marked as dealt with: %s" % (entry["mark"], error))
        self._note_trouble(entry["channel"], "removed_key", "A message came over %s from a key that has since left the address book. It is not handed over%s." % (
            entry["channel"], "; the archive has it" if archived else ""))

    def _archive_carried(self, entry):
        """The row of a message that came over a transport, as read writes one for a message over HTTPS: True when it was written."""
        if not self.archive_enabled:
            return False
        try:
            return self.archive("transport-%s" % entry["channel"], dict(entry, kind="received")) is not False
        except Exception as error:
            self._note_trouble(entry["channel"], "archive_failed", "a message that came over %s was handed over and could not be written to the archive: %s: %s. The archive does not have it." % (
                entry["channel"], error.__class__.__name__, error))
            return False

    def _carried_handed_over(self, collected):
        """What a read hands over that came over a transport: written to the archive and the trace, and then taken out of
        the carrier state.

        The trace is where the next message to that partner takes its seen
        from, as poll records a message over HTTPS there. A message over a
        transport went past it, so seen never named one, and aamio trace showed
        nothing of it (the exchange over one local network of 16 November 2026).
        """
        marks = []
        for entry in collected:
            if entry.get("mark") is None:
                continue
            entry["archived"] = self._archive_carried(entry)
            marks.append(entry["mark"])
            if entry.get("verified") is True and entry.get("from_key"):
                with self.lock:
                    self._trace_safely("received", self._trace_received, entry["channel"], None, entry)
        if not marks:
            return
        try:
            self.transport_service().taken(marks)
        except Exception as error:
            self._note_trouble("transports", "not_taken", "%d message(s) that came over a transport were handed over and could not be marked as taken: %s: %s. They may come again, with the same mark." % (
                len(marks), error.__class__.__name__, error))

    def _wait_with_transports(self, service, collected, limit, wait, answered, ask, not_asked_after, budget):
        """A read that waits, on the command line, with transports running: the inbox in short waits, and what came over a transport between them."""
        until = time.monotonic() + wait

        # What came over a transport that this read has looked at and could not hand over, as a message whose contact
        # could not be written down: it waits in the home for the next read, and only something new wakes this one. A
        # transport that kept such a message woke every slice at once, and with channels the service answered at once
        # the read went round without waiting until its time was up.
        seen = set()

        def something_came():
            # A carrier state closed after a write that failed has nothing to say: the wait runs out, and the read says why.
            try:
                return any(item[0] not in seen for item in service.carry().pending())
            except CARRY_ERRORS:
                return False

        several = len(answered) > 1
        swept = False
        while not collected:
            left = until - time.monotonic()
            if left <= 0:
                break
            piece = max(1, min(self.CARRIED_SLICE, int(left)))
            if several:
                # Every channel at once, and what comes over a transport meanwhile.
                why = self._wake_on_any(answered, piece, waiter=service._wait, also=something_came, max_bytes=budget["max_bytes"])
                if why == "channel":
                    for channel in answered:
                        ask(channel, 0, not_asked_after)
                    swept = True
            else:
                began = time.monotonic()
                state = ask(answered[0], piece, not_asked_after) if answered else None
                if not collected and answered and answered[0].more_at_service:
                    # The channel has what this read cannot take, as a message too large for the budget: it is said
                    # once, and the wait ends here, as when a channel wakes a read on several. It was asked for again
                    # and again, with the same cursor and the same budget, until the time was up.
                    swept = True
                elif not collected and (state not in ("ok", "gone") or time.monotonic() - began < piece / 2):
                    # A read the service did not hold, as one it answered at once because it is full, is no wait
                    # either: the rest of the slice waits on what comes over a transport.
                    service._wait(something_came, began + min(left, piece))
            taken = {entry["mark"] for entry in collected if entry.get("mark")}
            entries = self._carried_entries(service, skip=taken)
            self._carried_take(self._carried_ready(entries), collected, limit, budget)
            seen.update(entry["mark"] for entry in entries)
            if swept:
                # Every channel was asked once, and the wait ends here, whatever that found: a message too large for
                # the budget is said once, not asked for again and again with the same cursor and the same budget.
                break
        if several and not swept:
            # The wait ended without a channel waking it: every channel is asked once, the first as well.
            for channel in answered:
                ask(channel, 0, not_asked_after)

    @staticmethod
    def _plain_wait(condition, until):
        """Until condition holds or until: what a wait without transports does."""
        while True:
            if condition():
                return True
            left = until - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(0.05, left))

    def _wake_on_any(self, channels, seconds, waiter=None, also=None, max_bytes=None):
        """Wait up to seconds until one of the channels has something, or also says something came: "channel" or
        "transport" for which of them woke it, or None.

        It reads nothing for the caller. Each channel is held by a thread of its
        own in waits of up to WAKE_STEP seconds asking for one message, and the
        thread only says that something is there; the caller asks every channel
        afterwards through ask, so cursors, budgets and the replay register are
        moved in one place, and a message that came to a channel while the others
        were let go is in that answer too. A channel the service answers early
        for a reason of its own, a full worker or one going away, is asked again
        after a pause; one it answers early with nothing to say, or with an
        error, stops waking the read and is asked with the others at the end.

        A waking read asks with the read's byte budget, max_bytes, as the read
        does: a message larger than the budget comes back as too_large, not
        whole. When the client's read takes a timeout, it has one of its own,
        its step and ten seconds, for each wait on the network: a thread that
        holds one gives up soon after its step when the network stands still.
        A client whose read has the signature it had before, as one someone
        subclassed, is asked without it, as poll asks it.

        When not one thread could be started, the read waits out its time and
        every channel is asked at the end: a wait with no watchers used to end
        at once, and a caller that reads in a loop went round without waiting.
        """
        until = time.monotonic() + seconds
        # Something new over a transport before a channel is asked ends it at once: no channel is held for nothing.
        if also is not None and (waiter or self._plain_wait)(also, time.monotonic()):
            return "transport"
        woke = threading.Event()
        stop = threading.Event()
        client = self.client
        step_most = self.WAKE_STEP
        # Asked rather than assumed, as the MCP server asks for max_bytes: given to a read that does not take it,
        # every waking read raised TypeError at once, and the read came back without waiting.
        timed = _takes_keyword(client.read, "timeout")

        def watch(w, read_key, after):
            try:
                while not stop.is_set():
                    # The service waits whole seconds. The last step is rounded to the nearest one, and none is
                    # begun for less than half a second: the read itself ends at its time whatever a step does.
                    left = until - time.monotonic()
                    if left < 0.5:
                        return
                    step = max(1, min(step_most, int(left + 0.5)))
                    started = time.monotonic()
                    limits = {"limit": 1}
                    if max_bytes is not None:
                        limits["max_bytes"] = max_bytes
                    if timed:
                        limits["timeout"] = step + 10
                    status, data = client.read(w, read_key, after, step, **limits)
                    if stop.is_set():
                        return
                    if status != 200 or not isinstance(data, dict):
                        return
                    if data.get("messages") or any(data.get(flag) for flag in ("reset", "more", "too_large")):
                        woke.set()
                        return
                    # A step the service held to its end, as it says in waited or as it took here, is followed by the next.
                    waited = data.get("waited")
                    if (isinstance(waited, int) and not isinstance(waited, bool) and waited >= step) or time.monotonic() - started >= step - 0.5:
                        continue
                    if not data.get("note"):
                        return
                    stop.wait(min(2.0, max(0.0, until - time.monotonic())))
            except Exception:
                return

        threads = []
        for channel in channels:
            thread = threading.Thread(target=watch, args=(channel.w, channel.read_key, channel.after), name="aamio-wake", daemon=True)
            try:
                thread.start()
            except RuntimeError:
                continue  # no thread to spare: this channel is asked with the others at the end
            threads.append(thread)
        came = []

        def transport_came():
            if also is not None and also():
                came.append(True)
                return True
            return False

        def settled():
            # Every watcher stopped: the read goes on. With none started at all, it waits out its time.
            return woke.is_set() or transport_came() or (bool(threads) and all(not thread.is_alive() for thread in threads))

        wait_for = waiter or self._plain_wait
        try:
            wait_for(settled, until)
            if not woke.is_set() and not came and also is not None and time.monotonic() < until:
                # Every channel stopped waking early; what comes over a transport still gets the rest of the time.
                wait_for(transport_came, until)
        finally:
            stop.set()
        return "channel" if woke.is_set() else ("transport" if came else None)


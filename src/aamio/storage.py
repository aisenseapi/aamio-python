"""What this runtime keeps on the machine, who can read it, and for how long.

The service forgets a thread when it expires. This runtime does not: it keeps a
key, the read keys of open threads, an outbox, and, unless told otherwise, an
archive of decrypted messages. "Ephemeral" is about the network, and an outside
assessment on 18 September 2026 pointed out how easily it is read as a promise
about the whole system, and that mode 600 says little on Windows, where
inherited ACLs decide who reads a file.

So three things live here. Every file is opened private from its first byte.
A check says who can in fact read the home, by mode bits where those mean
something and by the access control list where they do not. And the archive is
a choice with a lifetime: keep, off, or so many days, with a ceiling on size.
"""

import errno
import hashlib
import json
import os
import re
import subprocess
import tempfile
import sys
import time

from .errors import CodedValueError

# How a file of the home is read: UTF-8, past a byte order mark at its start.
# An editor on Windows may leave one in front of a file that is whole
# otherwise. This runtime stopped on such a file where it had to have it, and
# where it did not, read it as not there: an archive told to keep nothing was
# kept again, and nothing said so (a check of 12 November 2026). The three
# runtimes read the home's own files past the mark. The key is not one of
# them: it holds the seed and nothing else. And what comes from outside the
# home, a message, a card, an add-on's answer, is read as it is.
HOME_ENCODING = "utf-8-sig"

ARCHIVE_MODES = ("keep", "off", "days")
DEFAULT_POLICY = {"mode": "keep", "days": None, "max_mb": None}

# What a channel may be called when its name is also a file's: letters, digits,
# dots, dashes and underscores, starting with a letter or a digit.
SAFE_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
# Names Windows takes for a device, with or without an extension after them.
DEVICE_NAME = re.compile(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\.|$)", re.IGNORECASE)


def is_safe_label(label):
    """Whether a label can be a file's name as it is: nothing in it leaves the folder or names a device."""
    return isinstance(label, str) and SAFE_LABEL.fullmatch(label) is not None and DEVICE_NAME.match(label) is None and not label.endswith(".")


def archive_name(label):
    """The file a channel's records go in, without its extension.

    The label, when it can be a file's name. A label that cannot, one an
    earlier version let through with a path or a device in it, is kept under a
    name made of its hash, inside the folder: written as it stood,
    ../../notes put what was read on that channel outside the home, in a file
    no policy ever pruned, and with:colon made a stream on Windows that no
    listing shows (a check of 12 November 2026). The name is the one the Node
    runtime and aamio-php give the same label, so a home has one file for it.
    """
    if is_safe_label(label):
        return label
    # A lone surrogate is written as U+FFFD, as the other two runtimes write it.
    text = str(label).encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    return "channel-" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]

# Who may have access to a private folder on Windows without it being a finding:
# the system itself, the administrators of the machine, and whoever created or
# owns the file. Everything else is somebody else.
WINDOWS_EXPECTED = {"S-1-5-18", "S-1-5-32-544", "S-1-3-0", "S-1-3-4"}

# SDDL writes the well known accounts as two letters and everyone else as a
# full SID. These are the ones that turn up on a folder; anything not here
# stays as it was written, which reads as an unknown account and is reported.
SDDL_SIDS = {
    "BA": "S-1-5-32-544",  # Administrators
    "SY": "S-1-5-18",      # SYSTEM
    "CO": "S-1-3-0",       # Creator owner
    "CG": "S-1-3-1",       # Creator group
    "WD": "S-1-1-0",       # Everyone
    "AU": "S-1-5-11",      # Authenticated users
    "BU": "S-1-5-32-545",  # Users
    "BG": "S-1-5-32-546",  # Guests
    "PU": "S-1-5-32-547",  # Power users
    "IU": "S-1-5-4",       # Interactive
    "NU": "S-1-5-2",       # Network
    "AN": "S-1-5-7",       # Anonymous
    "LS": "S-1-5-19",      # Local service
    "NS": "S-1-5-20",      # Network service
    "RC": "S-1-5-12",      # Restricted code
    "OW": "S-1-3-4",       # Owner rights. Missing here once, and a folder that
                           # Get-Acl called private came back with a finding
                           # against an account named "OW".
    "AC": "S-1-15-2-1",    # All application packages
    "AO": "S-1-5-32-548",  # Account operators
    "SO": "S-1-5-32-549",  # Server operators
    "PO": "S-1-5-32-550",  # Printer operators
    "BO": "S-1-5-32-551",  # Backup operators
    "RE": "S-1-5-32-552",  # Replicator
    "RU": "S-1-5-32-554",  # Pre-Windows 2000 compatible access
    "SU": "S-1-5-6",       # Service
    "PS": "S-1-5-10",      # Principal self
    "ED": "S-1-5-9",       # Enterprise domain controllers
}

# An alias this table does not know stays as the two letters it was written as,
# which reads as an account nobody recognises and is reported. That is the safe
# direction for a check about who can read your keys, and the test that runs both
# readers over one folder is what turns a gap here into a failure rather than a
# folder quietly called unsafe.
WINDOWS_NAMES = {
    "S-1-1-0": "Everyone",
    "S-1-5-11": "Authenticated Users",
    "S-1-5-32-545": "Users",
    "S-1-5-32-546": "Guests",
    "S-1-5-4": "Interactive",
}


def is_windows():
    return os.name == "nt"


def make_private_dir(path):
    """The folder, for this user only where mode bits mean that."""
    os.makedirs(path, mode=0o700, exist_ok=True)

    if not is_windows():
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass


def open_private(path, append=False):
    """A file nobody else can read, from its first byte.

    Made 600 after it was written, a file was readable by anyone for a moment.
    """
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC)
    handle = os.fdopen(os.open(path, flags, 0o600), "a" if append else "w", encoding="utf-8")

    if not is_windows():
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    return handle


def hold(path):
    """A lock on a file that the operating system holds for this process, taken in one step.

    Returns the open descriptor while it is held, and None when another open
    file holds it, in this process or in another. Raises OSError where the file
    cannot be opened or this system cannot lock it. The lock goes with the
    descriptor: let_go() lets go of it, and so does the end of the process,
    however that comes, so no lock outlives its owner.

    One byte with msvcrt on Windows, flock elsewhere. PHP's flock() takes the
    same lock: on Windows it locks the whole file, which covers the byte, so
    aamio-php and this runtime keep each other out of one home.

    The file is never removed. A lock on a file that was removed and made
    again is a lock on another file, and each of two runtimes would hold one.
    """
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)

    try:
        if is_windows():
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        os.close(fd)

        # A lock violation on Windows, a lock that would block elsewhere.
        if error.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, getattr(errno, "EDEADLOCK", errno.EACCES)):
            return None

        raise

    return fd


def let_go(fd):
    """Lets go of a lock from hold(), and closes the file, which would let go of it anyway."""
    try:
        if is_windows():
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    finally:
        os.close(fd)


def sync_dir(path):
    """After a rename: the new name is on disk only when the folder is.

    Windows has no such call for a folder, and the rename there is already
    journalled, so this does nothing on it.
    """
    if is_windows():
        return

    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return

    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


# Windows refuses a rename over a file another program holds, and a program that opens a file the moment it changes, as a
# sync client such as Dropbox does, holds it for a moment. Inside a Dropbox folder between a fifth and a half of the
# writes of state.json were refused, each for under a second, and outside it none (measured on 7 December 2026). A read
# whose write was refused handed its messages over with unsaved, and a reply_to it had learned was gone when its process
# ended, so the answer to it said unknown_address (a review of 7 December 2026). Two seconds in all, as the add-on list
# waits one.
REPLACE_TRIES, REPLACE_PAUSE = 40, 0.05


def replace(source, target, tries=None):
    """os.replace, tried again on Windows while another program holds the file, for up to two seconds.

    A refusal that lasts longer is raised as it was. Elsewhere a refused rename is a fact about the folder, and other
    errors are what they say: both are raised at once.

    tries is for a file that must not hold its writer that long and is dropped when it cannot be put in place, as the
    local status is: that many tries in all, with the same pause between them (a review of 14 December 2026).
    """
    tries = REPLACE_TRIES if tries is None else max(1, tries)
    for attempt in range(tries):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if not is_windows() or attempt == tries - 1:
                raise
            time.sleep(REPLACE_PAUSE)


def tighten(home):
    """Files an older version wrote with the default mode are made private. Returns what it changed."""
    changed = []

    if is_windows():
        return changed

    for folder, _, names in os.walk(home):
        for name in [None] + names:
            path = folder if name is None else os.path.join(folder, name)

            try:
                mode = os.stat(path).st_mode & 0o777
                wanted = 0o700 if name is None else 0o600

                if mode & 0o077:
                    os.chmod(path, wanted)
                    changed.append(path)
            except OSError:
                continue

    return changed


# ------------------------------------------------------- who can read it --


def _system_tool(*parts):
    """A Windows tool by its place in System32, so another one earlier on the path is not the one asked.

    Git Bash puts its own whoami.exe first, which answers /user with a usage
    error, and the second way of reading the access list read nothing (a check
    of 13 November 2026). The Node runtime and aamio-php ask them so too.
    """
    root = os.environ.get("SystemRoot") or os.environ.get("windir") or "C:\\Windows"
    # Never the bare name, which Windows looks for in the working directory
    # first: where System32 has no such tool, starting it fails, as it should.
    return os.path.join(root, "System32", *parts)


def windows_acl_findings(lines, me):
    """Findings from `sid|rights|type` lines, one per access rule. me is the current user's SID."""
    findings = []

    for line in lines:
        parts = [part.strip() for part in line.strip().split("|")]

        if len(parts) != 3 or parts[0] == "" or parts[2].lower() != "allow":
            continue

        sid, rights = parts[0], parts[1]

        if sid == me or sid in WINDOWS_EXPECTED:
            continue

        findings.append({
            "who": WINDOWS_NAMES.get(sid, sid),
            "rights": rights,
            "problem": "%s has access to this folder (%s), so the key and everything else in it can be read by others on this machine" % (WINDOWS_NAMES.get(sid, sid), rights),
        })

    return findings


def _windows_rules(path):
    quoted = path.replace("'", "''")
    script = (
        "$me = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value; 'me|' + $me; "
        "(Get-Acl -LiteralPath '%s').Access | ForEach-Object { "
        "$sid = try { $_.IdentityReference.Translate([System.Security.Principal.SecurityIdentifier]).Value } catch { $_.IdentityReference.Value }; "
        "'{0}|{1}|{2}' -f $sid, $_.FileSystemRights, $_.AccessControlType }" % quoted
    )
    run = subprocess.run([_system_tool("WindowsPowerShell", "v1.0", "powershell.exe"), "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True, timeout=30)

    if run.returncode != 0:
        raise OSError((run.stderr or run.stdout or "powershell failed").strip()[:200])

    lines = [line for line in run.stdout.splitlines() if line.strip()]
    me = next((line.split("|", 1)[1].strip() for line in lines if line.startswith("me|")), "")

    return me, [line for line in lines if not line.startswith("me|")]


def _windows_rules_icacls(path):
    """The same rules as Get-Acl, read with two .exe calls and no PowerShell module.

    Returns what `_windows_rules` returns, so the same parser reads both and a
    finding from here says what a finding from there says.
    """
    who = subprocess.run([_system_tool("whoami.exe"), "/user", "/fo", "csv", "/nh"],
                         capture_output=True, text=True, timeout=30)

    if who.returncode != 0:
        raise OSError((who.stderr or who.stdout or "whoami failed").strip()[:200])

    # "name","S-1-5-21-...". The SID is the last quoted field.
    fields = [part.strip().strip(chr(34)) for part in who.stdout.strip().split(",")]
    me = fields[-1] if fields else ""

    if not me.startswith("S-1-"):
        raise ValueError("whoami did not give a SID")

    # Resolve once so a relative path and its exported name refer to the same
    # target. icacls /save writes only the final name (empty for a drive root).
    path = os.path.abspath(path)
    with tempfile.TemporaryDirectory(prefix="aamio-acl-") as folder:
        saved = os.path.join(folder, "acl.txt")
        run = subprocess.run([_system_tool("icacls.exe"), path, "/save", saved],
                             capture_output=True, text=True, timeout=30)

        if run.returncode != 0:
            raise OSError((run.stderr or run.stdout or "icacls failed").strip()[:200])

        with open(saved, "rb") as handle:
            # icacls writes UTF-16. The file names the folder, then its DACL.
            exported = handle.read().decode("utf-16").splitlines()

    if len(exported) != 2 or os.path.normcase(exported[0]) != os.path.normcase(os.path.basename(path)):
        raise ValueError("icacls did not export exactly the requested folder")

    sddl = exported[1]
    # Recognise the complete DACL, not just any parenthesised fragments in a
    # truncated/unknown record. NO_ACCESS_CONTROL is not an empty private ACL.
    # A root can also export S: (for example its mandatory integrity label).
    # It does not grant access; only the D: rules belong in this check.
    matched = re.fullmatch(r"D:(?:P|AI|AR)*(?P<aces>(?:\([^()]*\))*)"
                           r"(?:S:(?:P|AI|AR)*(?:\([^()]*\))*)?", sddl)
    if matched is None:
        raise ValueError("icacls wrote an incomplete or unsupported access control list")

    lines = []

    for ace in re.findall(r"\(([^()]*)\)", matched.group("aces")):
        parts = ace.split(";")

        if len(parts) != 6:
            raise ValueError("icacls wrote an unsupported access rule")

        kind, rights, sid = parts[0].strip(), parts[2].strip(), parts[5].strip()

        if kind not in ("A", "D") or not rights or not sid or parts[3] or parts[4]:
            raise ValueError("icacls wrote an incomplete or unsupported access rule")

        # A is allow, and only allow rules say who can read this. A deny rule
        # that takes access away from someone is not a finding.
        if kind == "D":
            continue

        lines.append("%s|%s|allow" % (SDDL_SIDS.get(sid.upper(), sid), rights))

    return me, lines


def check(home):
    """Who can read the home, as far as this platform lets us find out.

    private is True, False, or None when it could not be checked, and a None is
    never reported as a yes.
    """
    result = {"home": home, "private": None, "how": None, "findings": []}

    if not os.path.isdir(home):
        result["how"] = "not checked: there is no such folder yet"
        return result

    if is_windows():
        result["how"] = "the folder's access control list, read with Get-Acl. Mode bits say nothing on Windows."

        try:
            me, rules = _windows_rules(home)
        except (OSError, subprocess.SubprocessError, ValueError) as first:
            # Get-Acl lives in Microsoft.PowerShell.Security, and on a machine
            # where that does not load there is no such command. The check used
            # to stop here and tell the reader to run icacls by hand, which is
            # the one check about who can read the decrypted archive going quiet
            # on an unknown number of machines while naming its own way out.
            #
            # icacls is an .exe and needs no module. It is asked for SDDL rather
            # than for what it prints, because what it prints is account names
            # and those are translated: a Norwegian Windows says
            # NT-MYNDIGHET\Godkjente brukere where an English one says
            # NT AUTHORITY\Authenticated Users. SDDL gives SIDs.
            try:
                me, rules = _windows_rules_icacls(home)
                result["how"] = ("the folder's access control list, read with icacls after Get-Acl "
                                 "was not available (%s). Mode bits say nothing on Windows." % first.__class__.__name__)
            except (OSError, subprocess.SubprocessError, ValueError, UnicodeError) as second:
                result["how"] = ("not checked: the access control list could not be read, "
                                 "by Get-Acl (%s) or by icacls (%s)"
                                 % (first.__class__.__name__, second.__class__.__name__))
                result["fix"] = "Run `icacls \"%s\"` and see that only you, SYSTEM and Administrators are listed." % home
                return result

        result["findings"] = windows_acl_findings(rules, me)
        result["private"] = not result["findings"]

        if result["findings"]:
            result["fix"] = "Remove the inherited access and keep your own: icacls \"%s\" /inheritance:r /grant:r \"%%USERNAME%%\":(OI)(CI)F" % home

        return result

    result["how"] = "owner and mode bits of the folder and every file in it"

    for folder, _, names in os.walk(home):
        for name in [None] + names:
            path = folder if name is None else os.path.join(folder, name)

            try:
                found = os.stat(path)
            except OSError:
                continue

            if hasattr(os, "getuid") and found.st_uid != os.getuid():
                result["findings"].append({"path": path, "problem": "owned by another user (uid %d)" % found.st_uid})
            elif found.st_mode & 0o077:
                result["findings"].append({"path": path, "problem": "readable by others (mode %o)" % (found.st_mode & 0o777)})

    result["private"] = not result["findings"]

    if result["findings"]:
        result["fix"] = "chmod -R go-rwx \"%s\"" % home

    return result


# ------------------------------------------------------------ the archive --


def read_policy(home):
    """The archive policy of this home. No file means keep, which is what every version did."""
    try:
        with open(os.path.join(home, "config.json"), encoding=HOME_ENCODING) as handle:
            stored = json.load(handle).get("archive")
    except (OSError, ValueError, AttributeError):
        stored = None

    policy = dict(DEFAULT_POLICY)

    if isinstance(stored, dict) and stored.get("mode") in ARCHIVE_MODES:
        policy["mode"] = stored["mode"]

        if isinstance(stored.get("days"), int) and stored["days"] > 0:
            policy["days"] = stored["days"]

        if isinstance(stored.get("max_mb"), (int, float)) and stored["max_mb"] > 0:
            policy["max_mb"] = stored["max_mb"]

    if policy["mode"] == "days" and not policy["days"]:
        policy["mode"] = "keep"

    return policy


def parse_policy(text, max_mb=None):
    """keep, off or days:N, as typed on the command line."""
    text = (text or "").strip().lower()
    policy = dict(DEFAULT_POLICY)

    if text in ("keep", "off"):
        policy["mode"] = text
    elif text.startswith("days:") and text[5:].isdigit() and int(text[5:]) > 0:
        policy.update(mode="days", days=int(text[5:]))
    else:
        raise CodedValueError("invalid_archive", "the archive is keep, off or days:N with N a whole number of days, not %r" % text)

    if max_mb is not None:
        if max_mb <= 0:
            raise CodedValueError("invalid_archive", "--max-mb is a size above zero")

        policy["max_mb"] = max_mb

    return policy


def describe(policy):
    """One sentence a person or a model can act on."""
    # The ceiling holds each time the archive is tidied, not at every write:
    # under one of 128 bytes a row of 415 stayed until the next tidying, where
    # this said never more than (the fifth release check of 14 November 2026).
    size = " Each time it is tidied, when a runtime starts and at most once an hour after, the oldest go first until it holds no more than %s MB, so in between it can hold more." % policy["max_mb"] if policy.get("max_mb") else ""

    if policy["mode"] == "off":
        return "Nothing decrypted is written to this machine. The key, the read keys of open threads and the outbox with sealed bytes still are, since the runtime cannot work without them."

    if policy["mode"] == "days":
        return "Decrypted messages and receipts are kept in archive/ for %d days, then removed.%s The service itself keeps nothing past a thread's expiry: this archive is yours, on this machine." % (policy["days"], size)

    return "Decrypted messages and receipts are kept in archive/ until you remove them.%s The service itself keeps nothing past a thread's expiry: this archive is yours, on this machine. `aamio archive days:30` gives it a lifetime, `aamio archive off` stops it." % size


def raw_lines(path):
    """The lines of a file of the home as bytes, without their line ends, the first past a byte order mark."""
    with open(path, "rb") as handle:
        data = handle.read()

    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]

    lines = data.split(b"\n")

    if lines and lines[-1] == b"":
        lines.pop()

    return lines


def _records(path):
    """Each line of an archive file as it is, with the time its record gives, or None when it gives none.

    A line that is not UTF-8 gives none, and is kept byte for byte: what cannot
    be told old is not thrown away as old, and not written back changed. Read
    as text, one such line stopped the prune, and with it the runtime that
    pruned at its start (a check of 12 November 2026).
    """
    for raw in raw_lines(path):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = None

        if text is not None and not text.strip():
            continue

        if text is None and not raw:
            continue

        try:
            at = json.loads(text).get("at") if text is not None else None
        except (ValueError, AttributeError):
            at = None

        yield (float(at) if isinstance(at, (int, float)) else None), raw + b"\n"


def _row_key(raw):
    """The delivery a received record names, as (w, seq, sha256), or None for any other line."""
    try:
        row = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None

    if not isinstance(row, dict) or row.get("kind") != "received" or not isinstance(row.get("w"), str) or type(row.get("seq")) is not int:
        return None

    return (row["w"], row["seq"], row["sha256"] if isinstance(row.get("sha256"), str) else None)


def prune(home, policy, now=None, everything=False, taken=None):
    """Removes what the policy no longer keeps. Returns how many records went, and how many bytes are left.

    A record this cannot date is kept: what cannot be told old is not thrown
    away as old. Each file is rewritten beside itself and renamed over, so a
    crash in the middle leaves the old file whole. A set given as taken gets
    the delivery of each received record that went, so a runtime can say so on
    a message it still holds (the sixth release check of 14 November 2026).
    A record goes into it once its file is written again without it, or
    removed: a file that could not be replaced keeps its records, and a
    tidying that stopped part way has said what did go (the seventh release
    check of 14 November 2026).
    """
    # The deliveries each file is to lose, given to taken once it has lost them.
    planned = {}

    def went(name, line):
        key = _row_key(line)
        if key is not None:
            planned.setdefault(name, set()).add(key)

    def done(name):
        if taken is not None:
            taken.update(planned.get(name, ()))

    folder = os.path.join(home, "archive")
    now = time.time() if now is None else now
    removed = 0

    if not os.path.isdir(folder):
        return {"removed": 0, "bytes": 0}

    names = sorted(name for name in os.listdir(folder) if name.endswith(".jsonl"))

    if everything:
        for name in names:
            for _, line in _records(os.path.join(folder, name)):
                removed += 1
                went(name, line)
            os.remove(os.path.join(folder, name))
            done(name)

        sync_dir(folder)
        return {"removed": removed, "bytes": 0}

    kept = {}
    horizon = now - policy["days"] * 86400 if policy.get("mode") == "days" and policy.get("days") else None

    for name in names:
        kept[name] = []

        for at, line in _records(os.path.join(folder, name)):
            if horizon is not None and at is not None and at < horizon:
                removed += 1
                went(name, line)
            else:
                kept[name].append((at, line))

    ceiling = int(policy["max_mb"] * 1024 * 1024) if policy.get("max_mb") else None

    if ceiling is not None:
        total = sum(len(line) for records in kept.values() for _, line in records)
        oldest_first = sorted(((at if at is not None else now, name, index) for name, records in kept.items() for index, (at, _) in enumerate(records)))
        gone = set()

        for at, name, index in oldest_first:
            if total <= ceiling:
                break

            total -= len(kept[name][index][1])
            gone.add((name, index))
            removed += 1
            went(name, kept[name][index][1])

        for name in kept:
            kept[name] = [record for index, record in enumerate(kept[name]) if (name, index) not in gone]

    left = 0

    for name, records in kept.items():
        path = os.path.join(folder, name)
        text = b"".join(line for _, line in records)
        left += len(text)

        if removed == 0:
            continue

        with open_private(path + ".tmp") as handle:
            # The lines as they were, byte for byte.
            handle.buffer.write(text)
            handle.flush()
            os.fsync(handle.fileno())

        replace(path + ".tmp", path)
        done(name)

    if removed:
        sync_dir(folder)

    return {"removed": removed, "bytes": left}


def status(home, policy):
    folder = os.path.join(home, "archive")
    files, size, oldest = 0, 0, None

    if os.path.isdir(folder):
        for name in os.listdir(folder):
            if not name.endswith(".jsonl"):
                continue

            files += 1
            size += os.path.getsize(os.path.join(folder, name))

            for at, _ in _records(os.path.join(folder, name)):
                if at is not None and (oldest is None or at < oldest):
                    oldest = at

    return {"policy": policy, "means": describe(policy), "files": files, "bytes": size, "oldest_at": None if oldest is None else int(oldest)}


def leftovers(home):
    """Temporary files an interrupted write left behind. The file they were to replace is whole."""
    found = []

    for folder, _, names in os.walk(home):
        found.extend(os.path.join(folder, name) for name in names if name.endswith(".tmp"))

    return found


if __name__ == "__main__":
    print(json.dumps(check(sys.argv[1] if len(sys.argv) > 1 else os.path.expanduser("~/.aamio")), indent=2))

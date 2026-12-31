"""The TXT records of one name, from the resolver this machine is set up with. Python's standard library has no such lookup.

Windows is asked through its own DnsQuery, which knows the machine's servers and policies. Everywhere else the question
goes to the servers in /etc/resolv.conf, over UDP and again over TCP when the answer did not fit. Only the name asked
for leaves the machine, and what comes back is a stranger's word until the caller has compared it with something.
"""

import os
import secrets
import socket
import struct
import time

TXT, CNAME = 16, 5
TRY_SECONDS = 3        # for one server, before the next is asked
TOTAL_SECONDS = 9      # for one name
RESOLV_CONF = "/etc/resolv.conf"


class Unanswered(OSError):
    """No server gave an answer that could be read. That is not the same as a name without a record."""


def txt(name):
    """What each TXT record at name holds, as bytes, its strings joined. A name with none, or that is an alias, has []."""
    return _windows(name) if os.name == "nt" else ask(name, _servers())


def _servers(path=RESOLV_CONF):
    found = []
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                words = line.split()
                if len(words) > 1 and words[0] == "nameserver":
                    found.append((words[1], 53))
    except OSError:
        pass
    # As the C library does: three at most, and this machine itself when none is named.
    return found[:3] or [("127.0.0.1", 53)]


def ask(name, servers):
    """The records of name from the first of these servers that answers, each tried twice."""
    until = time.monotonic() + TOTAL_SECONDS
    why = "no name server"
    for server in servers * 2:
        left = until - time.monotonic()
        if left <= 0:
            break
        try:
            return _ask_one(name, server, time.monotonic() + min(TRY_SECONDS, left))
        except (OSError, ValueError, struct.error, IndexError) as error:
            why = str(error) if isinstance(error, Unanswered) else error.__class__.__name__
    raise Unanswered("%s: %s" % (name, why))


def _ask_one(name, server, until):
    # A number nobody can guess, and a socket that takes answers from that server alone.
    number = secrets.token_bytes(2)
    question = b"".join(struct.pack("B", len(label)) + label.encode("ascii") for label in name.split(".")) + b"\0" + struct.pack(">HH", TXT, 1)
    query = number + struct.pack(">HHHHH", 0x0100, 1, 0, 0, 0) + question
    family, kind, protocol, _, address = socket.getaddrinfo(server[0], server[1], type=socket.SOCK_DGRAM, flags=socket.AI_NUMERICHOST)[0]
    with socket.socket(family, kind, protocol) as sock:
        sock.connect(address)
        sock.send(query)
        while True:
            _wait(sock, until)
            answer = sock.recv(65535)
            # Another answer to this port, late or made up, is passed over and the real one waited for.
            if answer[:2] == number and len(answer) >= 12:
                break
    if answer[2] & 0x02:
        answer = _over_tcp(query, family, address, until)
    return _records(answer, query)


def _over_tcp(query, family, address, until):
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        _wait(sock, until)
        sock.connect(address)
        sock.sendall(struct.pack(">H", len(query)) + query)
        size = struct.unpack(">H", _exactly(sock, 2, until))[0]
        return _exactly(sock, size, until)


def _exactly(sock, size, until):
    data = b""
    while len(data) < size:
        _wait(sock, until)
        more = sock.recv(size - len(data))
        if not more:
            raise Unanswered("the answer was cut short")
        data += more
    return data


def _wait(sock, until):
    left = until - time.monotonic()
    if left <= 0:
        raise Unanswered("no answer in time")
    sock.settimeout(left)


def _records(answer, query):
    """The TXT records in one answer to this query, for the name asked about and no other."""
    number, flags, questions, answers = struct.unpack(">2sHHH", answer[:8])
    if number != query[:2] or not flags & 0x8000 or flags & 0x7800 or flags & 0x0200:
        raise Unanswered("the answer was not to this question")
    code = flags & 15
    if code == 3:
        return []
    if code:
        raise Unanswered("the name server answered code %d" % code)
    end = len(query)
    if questions != 1 or answer[12:end].lower() != query[12:].lower():
        raise Unanswered("the answer was not to this question")
    asked, _ = _name(query, 12)
    found, at, aliased = [], end, False
    for _ in range(answers):
        owner, at = _name(answer, at)
        kind, group, _, size = struct.unpack(">HHIH", answer[at:at + 10])
        at += 10
        data = answer[at:at + size]
        if len(data) != size:
            raise Unanswered("the answer was cut short")
        at += size
        if group == 1 and owner == asked:
            aliased = aliased or kind == CNAME
            if kind == TXT:
                found.append(_strings(data))
    return [] if aliased else found


def _name(data, at):
    """The name that starts at a place in an answer, in lower case, and where what follows it starts."""
    labels, after, jumps = [], None, 0
    while True:
        size = data[at]
        if size >= 0xC0:
            after = at + 2 if after is None else after
            at, jumps = (size & 0x3F) << 8 | data[at + 1], jumps + 1
            if jumps > 20:
                raise Unanswered("the answer goes in a ring")
        elif size > 63 or len(labels) > 127:
            raise Unanswered("the answer could not be read")
        elif size:
            labels.append(data[at + 1:at + 1 + size].lower())
            at += 1 + size
        else:
            return b".".join(labels), at + 1 if after is None else after


def _strings(data):
    """One record's strings, joined: a record can hold several, and they are one value."""
    joined, at = b"", 0
    while at < len(data):
        size = data[at]
        if at + 1 + size > len(data):
            raise Unanswered("the answer was cut short")
        joined += data[at + 1:at + 1 + size]
        at += 1 + size
    return joined


def _windows(name):
    import ctypes

    record = _record_type()
    first = ctypes.POINTER(record)()
    api = ctypes.WinDLL("dnsapi")
    # 0x1000 is the name as it stands, with no suffix of this machine's put after it.
    status = api.DnsQuery_W(ctypes.c_wchar_p(name), ctypes.c_ushort(TXT), ctypes.c_ulong(0x1000), None, ctypes.byref(first), None)
    try:
        # 9003 is no such name, and 9501 a name with no such record.
        if status in (9003, 9501):
            return []
        if status:
            raise Unanswered("%s: Windows answered %d" % (name, status))
        return _listed(first, name)
    finally:
        if first:
            api.DnsRecordListFree(first, ctypes.c_int(1))


def _record_type():
    """DNS_RECORDW of windns.h, with the part a TXT record has."""
    import ctypes
    from ctypes import wintypes

    class Record(ctypes.Structure):
        pass

    Record._fields_ = [("next", ctypes.POINTER(Record)), ("name", ctypes.c_wchar_p), ("kind", wintypes.WORD), ("length", wintypes.WORD),
                       ("flags", wintypes.DWORD), ("ttl", wintypes.DWORD), ("reserved", wintypes.DWORD),
                       ("count", wintypes.DWORD), ("strings", ctypes.c_wchar_p * 1)]
    return Record


def _listed(first, name):
    """The TXT records for name in Windows' list. It holds the other parts of an answer too, and an alias it went through."""
    import ctypes

    found, aliased, record = [], False, first
    while record:
        one = record.contents
        # The low two bits say which part: 1 is the answer itself.
        if one.flags & 3 == 1 and (one.name or "").rstrip(".").lower() == name.lower():
            aliased = aliased or one.kind == CNAME
            if one.kind == TXT:
                strings = ctypes.cast(ctypes.byref(one, type(one).strings.offset), ctypes.POINTER(ctypes.c_wchar_p))
                found.append("".join(strings[i] or "" for i in range(one.count)).encode("utf-8", "replace"))
        record = one.next
    return [] if aliased else found

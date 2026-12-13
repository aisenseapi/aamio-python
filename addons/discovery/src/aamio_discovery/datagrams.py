"""The datagrams of the discovery add-on: sent once or a few times, heard for a while, bounded in every way.

A card's datagram is AC1, a newline, the card, a newline and its proof, all of it ASCII: at most 4 + 128 + 1 + 105
bytes, far under MAX_DATAGRAM. What comes that is not one is counted and passed over: nothing from the network ends a
listener, and nothing it carries is more than text to be checked.

Only private, loopback and link-local IPv4 addresses are used, given as numbers: never a name to resolve, the wildcard,
a multicast or a public address. A listening socket is bound to one address and its port, never to all of them, and
never shared with another program, so two listeners on one machine cannot divide what comes between them. Where the
system hands a broadcast only to a socket bound to the broadcast address, as Linux and macOS do, a second socket is
bound there; Windows hands it to the one bound to the machine's own address, and refuses a bind to a broadcast address.
"""

import contextlib
import errno
import ipaddress
import os
import re
import select
import socket
import time

CARD_MAGIC = b"AC1\n"
MAX_DATAGRAM = 4096
PORT = 47475
# The most datagrams one listening keeps: a network that sends more is counted, not kept.
HEARD_MOST = 64
LOCAL_NETWORKS = tuple(ipaddress.IPv4Network(value) for value in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "169.254.0.0/16"))
PRIVATE_NETWORKS = LOCAL_NETWORKS[:3]


class Refused(ValueError):
    """An argument that cannot be used, with the reason a program reads and the fix a person reads."""

    def __init__(self, reason, fix):
        super().__init__(fix)
        self.reason = reason
        self.fix = fix


def local_ipv4(value, what):
    """value as a numeric private, loopback or link-local IPv4 address, or Refused."""
    try:
        address = ipaddress.IPv4Address(value) if isinstance(value, str) and value.count(".") == 3 else None
    except (ipaddress.AddressValueError, ValueError):
        address = None
    if address is None or address.is_unspecified or address.is_multicast or not any(address in network for network in LOCAL_NETWORKS):
        raise Refused("invalid_" + what, "%s is a numeric private, loopback or link-local IPv4 address, as 192.168.1.20: never a name, 0.0.0.0, "
                                         "a multicast or a public address" % what)
    return str(address)


def port_of(value):
    """value as a port from 1 to 65535, PORT when it is left out, or Refused."""
    if value is None or value == "":
        return PORT
    if isinstance(value, int) and not isinstance(value, bool):
        number = value
    elif isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 5:
        number = int(value)
    else:
        number = None
    if number is None or not 1 <= number <= 65535:
        raise Refused("invalid_port", "port is a whole number from 1 to 65535, %d if left out" % PORT)
    return number


def network_of(cidr, what):
    """The network the owner names as this machine's address on it with the network's prefix, as 192.168.1.20/24:
    (the machine's address, the network), or Refused. The broadcast address is that network's, never one guessed from
    the last number of an address: 192.168.1.127 is the broadcast of a /25 and an ordinary host on a /24."""
    # The prefix as its length alone, as the other editions read it: never a netmask written out.
    try:
        interface = ipaddress.IPv4Interface(cidr) if isinstance(cidr, str) and re.fullmatch(r"[0-9.]{7,15}/[0-9]{1,2}", cidr) else None
    except (ipaddress.AddressValueError, ipaddress.NetmaskValueError, ValueError):
        interface = None
    fix = "%s is this machine's address on the network with the network's prefix, as 192.168.1.20/24" % what
    if interface is None:
        raise Refused("invalid_" + what, fix)
    network = interface.network
    if not 8 <= network.prefixlen <= 30 or not any(network.subnet_of(private) for private in PRIVATE_NETWORKS):
        raise Refused("invalid_" + what, "a broadcast goes only on a private IPv4 network with a prefix from /8 to /30: " + fix)
    if interface.ip in (network.network_address, network.broadcast_address):
        raise Refused("invalid_" + what, "%s is no host address on %s: %s" % (interface.ip, network, fix))
    return str(interface.ip), network


def card_datagram(card, proof):
    """The datagram that carries a card and its proof."""
    return CARD_MAGIC + card.encode("ascii") + b"\n" + proof.encode("ascii")


KNOCK_MAGIC = b"AK1\n"
# A knock is a poke on the local network, made and signed by the core (aamio poke send --over lan): this add-on carries
# it as it is and checks nothing in it but its start, its size and that it is text.
KNOCK_MOST = 2048


def knock_of(data):
    """A datagram that carries a knock, as text, or None for one that does not."""
    if not data.startswith(KNOCK_MAGIC) or len(data) > KNOCK_MOST:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def card_of(data):
    """(card, proof) from a datagram that carries a card, or None for one that does not."""
    if not data.startswith(CARD_MAGIC):
        return None
    try:
        parts = data[len(CARD_MAGIC):].decode("ascii").split("\n")
    except UnicodeDecodeError:
        return None
    return (parts[0], parts[1]) if len(parts) == 2 else None


def _exclusive(sock):
    """No other program may take the same port beside this socket, as Windows would let one that asks for it."""
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)


class NotAllSent(OSError):
    """A send that stopped: sent is how many datagrams the system took before it, 0 when none did."""

    def __init__(self, cause, sent):
        super().__init__(getattr(cause, "errno", None), str(cause))
        self.sent = sent


def send(data, host, port, source=None, broadcast=False, repeat=1, interval=1.0, sleep=time.sleep):
    """data to host:port, repeat times with interval seconds between: how many went. From source when it is given, an
    address of this machine. Sent without a receipt: NotAllSent when the system would not send one whole, with how
    many went before it, since one that went may be heard."""
    sent = 0
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            if source is not None:
                sock.bind((source, 0))
            if broadcast:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            for index in range(repeat):
                if index:
                    sleep(interval)
                if sock.sendto(data, (host, port)) != len(data):
                    raise OSError(errno.EMSGSIZE, "the whole datagram was not sent")
                sent += 1
    except NotAllSent:
        raise
    except OSError as error:
        raise NotAllSent(error, sent) from error
    return sent


def own_broadcast_socket():
    """Whether this system hands a broadcast only to a socket bound to the broadcast address: Linux, the BSDs and macOS
    do, and Windows hands it to the one bound to the machine's own address."""
    return os.name != "nt"


def listen(bind, port, seconds, network=None, clock=time.monotonic, ready=None):
    """What came to bind:port for seconds, and to the broadcast address of network as well when it is given:
    {"bound", "heard": [(source, data)], "after_ms", "received", "ignored", "reasons"}, where after_ms has, for each one
    heard, the milliseconds from the start of the listening to when it came. OSError when a socket cannot be bound.
    ready, when given, is called once every socket is bound, and never when one could not be."""
    addresses = [(bind, port)]
    if network is not None and own_broadcast_socket():
        addresses.append((str(network.broadcast_address), port))
    heard, after, received, reasons = [], [], 0, {}

    def passed_over(reason):
        reasons[reason] = reasons.get(reason, 0) + 1

    with contextlib.ExitStack() as stack:
        sockets = []
        for address in addresses:
            sock = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            _exclusive(sock)
            sock.bind(address)
            sock.setblocking(False)
            sockets.append(sock)
        if ready is not None:
            ready()
        start = clock()
        until = start + seconds
        while True:
            left = until - clock()
            if left <= 0:
                break
            ready, _, _ = select.select(sockets, [], [], min(0.25, left))
            for sock in ready:
                try:
                    data, source = sock.recvfrom(MAX_DATAGRAM + 1)
                except (BlockingIOError, InterruptedError):
                    continue
                except OSError as error:
                    # Windows takes a datagram larger than the buffer away and says so, where Linux hands over a part.
                    if error.errno not in (errno.EMSGSIZE, 10040) and getattr(error, "winerror", None) != 10040:
                        raise
                    data, source = None, None
                received += 1
                if data is None or len(data) > MAX_DATAGRAM:
                    passed_over("too_large")
                    continue
                try:
                    local_ipv4(source[0], "source")
                except Refused:
                    passed_over("not_local")
                    continue
                if len(heard) >= HEARD_MOST:
                    passed_over("too_many")
                    continue
                heard.append(("%s:%d" % source, data))
                after.append(max(0, int((clock() - start) * 1000)))
    return {"bound": ["%s:%d" % address for address in addresses], "heard": heard, "after_ms": after, "received": received,
            "ignored": sum(reasons.values()), "reasons": reasons}

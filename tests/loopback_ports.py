"""Choose loopback ports for tests that hand an address to a child process."""

import errno
import os
import random
import socket
import threading
from contextlib import ExitStack


def _worker_ports():
    # The first UDP port in each block is a lease shared by cooperating test
    # processes on this host. The OS releases it even if a worker crashes.
    blocks = list(range(16384, 32768, 256))
    random.SystemRandom().shuffle(blocks)
    with ExitStack() as leases:
        for first in blocks:
            lease = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                lease.bind(("127.0.0.1", first))
            except OSError as exc:
                lease.close()
                if exc.errno in (errno.EADDRINUSE, errno.EACCES):
                    continue
                raise
            leases.enter_context(lease)
            yield from range(first + 1, first + 256)
        raise RuntimeError("No loopback port blocks left for the test worker")


_ports = _worker_ports()
_lock = threading.Lock()


def free_ports(count, kind=socket.SOCK_STREAM):
    # Keep this batch open until all its members are distinct. The interface
    # under test takes a port number, so the probes must close before it binds.
    with _lock, ExitStack() as probes:
        ports = []
        for _ in range(count):
            probe = probes.enter_context(socket.socket(socket.AF_INET, kind))
            if "PYTEST_XDIST_WORKER" in os.environ:
                while True:
                    port = next(_ports)
                    try:
                        probe.bind(("127.0.0.1", port))
                    except OSError as exc:
                        if exc.errno in (errno.EADDRINUSE, errno.EACCES):
                            continue
                        raise
                    break
            else:
                probe.bind(("127.0.0.1", 0))
            ports.append(probe.getsockname()[1])
        return ports


def free_udp_ports(count):
    return free_ports(count, socket.SOCK_DGRAM)


def free_tcp_port():
    return free_ports(1)[0]


def free_udp_port():
    return free_udp_ports(1)[0]

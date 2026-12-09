# Changelog

aamio-bt, the add-on. Dates are the day the version was committed; it is
tagged on release, and the two are the same day. Every entry says what changed
for somebody using it.

## 0.1.1 - 2026-12-10

What the field test of 9 December 2026 found between a CardputerZero, Linux
with BlueZ, and a Windows laptop. Not released yet.

- **On Linux, ready names the adapter's own address.** A socket bound to any
  adapter names itself `00:00:00:00:00:00` there, and 0.1.0 said that as where
  the machine is reached, so `aamio transport here bt` and a card gave a wrong
  address. Now the address comes from the kernel, as `hciconfig` reads it.
  While it cannot be read, ready names no address rather than a wrong one, and
  names it in a new ready once an adapter is up.
- **On Linux, status says when this machine takes no new connections.** A
  machine whose adapter is not connectable opens connections and takes none,
  so another machine could not reach it, and nothing said so. Now status says
  it, with what makes the adapter connectable, and says it again when the
  adapter takes new connections. Both are said as up: frames still go over the
  connections this machine opens. The adapter is looked at every ten seconds.
- **A ready never says fewer sends read than one before it.** The channel
  opens on a thread of its own, and a ready worked out there before a send was
  read could be written after that send's ready, which the core refuses as a
  fault of the transport.

## 0.1.0 - 2026-11-22

The first release: aamio over classic Bluetooth, RFCOMM, with Python's own
sockets on Windows and Linux.

# Changelog

aamio-files, the add-on. Dates are the day the version was committed. Every
entry says what changed for somebody using it.

## 0.3.0 - 2026-12-09

Not offered for download yet: 0.2.1 is the version at aamio.at. The wire
format is the same as in 0.2.0 and 0.2.1, `body.data.files` version 1.

- **A receiver can take an offer by its owner's rules, with nobody at the
  keyboard.** `receive --accept-if name=rapport-*.txt,max-bytes=4096` or
  `--accept-if sha256=<64 hex>` answers in place of the question. A rule names
  the file or its SHA-256 and may bound its size; everything in one rule must
  hold, any one rule may accept, and an offer no rule fits is declined, never
  stored. A rule with neither name nor sha256, a name with anything but the
  characters of a file name and `*` and `?`, or a size over 16384 stops the
  command before anything starts. Without rules the owner is asked as before.
- **A channel of its own for one receive.** `receive --open-channel` opens a
  channel only the partner may write to and waits for the offer there; `--ttl`
  is its lifetime, 30 to 3600 seconds, 1800 when not given. With
  `--handover-to ADDRESS` its address goes there sealed and signed, as with
  `aamio board channel KEY --reply-to`; without it nothing is sent and the
  address is printed.
- **A channel that has ended says so, with exit code 3.** 0.2.1 stopped with
  exit code 1 and "Kunne ikke lese filkanalen (HTTP 410)" when the channel had
  expired, the same code as any other trouble. Now a channel or an inbox that
  has expired, been swept, or been replaced by another thread at its address
  ends the command with exit code 3, and the message says which it was and
  what to do: start again for the inbox, open a new channel for a channel.
- **A transfer that waits past the end of the inbox goes on.** The runtime
  gives the inbox a new address when less than three minutes of its hour are
  left, and 0.2.1 read the inbox it had started with to the end: a wait that
  outlasted it stopped with HTTP 410, while presence went on naming the old
  address. Now the transfer follows the runtime to the new inbox, publishes it
  in presence, asks for answers there, and reads the old one beside it until
  it ends, since a partner may have written there already.
- **The sender prints the transfer's id** beside the offer, as the receiver
  does, so the two sides can be matched.
- **`--log FILE` keeps a log of the transfer:** one JSON line per event with
  the time, the partner's local name and the first eight characters of its
  key, the transfer's id, name, size and SHA-256, and where a received file
  was stored. Never a key or what a file holds. Every line is flushed to disk
  before the transfer goes on, and on Linux and macOS a new log is readable by
  its owner only. Without `--log` nothing is written.

## 0.2.1 - 2026-12-09

- **A receiver waiting for a file can still be found after two minutes.** While
  it waits for an offer in its inbox, the receiver now publishes its presence
  again, every 60 seconds as the core does, and tries again after a failure. In
  0.2.0 it published once, when it started: the record lived 120 seconds while
  the receiver waited 180 by default, so a sender who looked the partner up
  late was told it was offline. Waiting on a channel taken from a poke, or for
  the receipt, publishes nothing.
- **It needs aamio 0.7.9, exactly.** It uses parts of the runtime that are not
  promised outside it (`_send`, `_read_entry` and `_bound_partner`), so the
  version is pinned.
- **It is offered at aamio.at, not on PyPI:** the wheel
  https://aamio.at/downloads/aamio-files/aamio_files-0.2.1-py3-none-any.whl,
  the source package beside it, and the sums of both in
  https://aamio.at/downloads/aamio-files/SHA256SUMS.txt.

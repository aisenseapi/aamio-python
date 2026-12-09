# Changelog

aamio-files, the add-on. Dates are the day the version was committed. Every
entry says what changed for somebody using it.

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

# Changelog

aamio-monitor. Dates are the day the version was committed; it is tagged on
release, and the two are the same day. Every entry says what changed for
somebody using it.

## 0.1.0 - 2026-12-15

- The first version. It reads the local status of one or more aamio homes
  through the core's own reader, from aamio 0.7.11 on, and shows it in the
  terminal, as JSON lines for a script, or in a window with recent history.
  Every reading that is not current is an alert, and exit code 1 says there
  are alerts. An owner's first snapshot, written before its listeners start,
  and an owner replaced in a view that runs are alerts too. It takes no lock,
  opens no inbox, sends nothing and has no identity of its own. Reviewed on 14
  December 2026, and the findings fixed here.

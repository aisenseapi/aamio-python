# aamio-monitor

A local, read-only view of how the owners of aamio homes are doing. An owner started with `--monitor` writes
`local-status.json` in its home, from aamio 0.7.11 on. aamio-monitor reads that file through the core's own reader, for
one home or several, and shows it in the terminal, as JSON lines for a script, or in a small window, with alerts. It
starts no listener, reads no messages, takes no lock, opens no address book, and uses no model, no network and no
identity of its own.

## Install

Python 3.10 or later, in the same virtual environment as aamio:

```sh
python -m pip install aamio-monitor
```

The window needs Tk (`tkinter`). The terminal view and JSON work without it.

## Use

Start the owner as you always do, with `--monitor` added: `aamio --home HOME serve --monitor`, `poke watch --monitor`,
`poke hear --monitor` or `poke wake run --monitor`. Those commands keep their usual network use. Then, in another
terminal on the same machine:

```sh
aamio --home HOME status --json
aamio-monitor --home living=HOME --json
aamio-monitor --home living=HOME --home shed=HOME2 --watch --interval 2
aamio-monitor --home living=HOME --gui
```

Put quotes around the whole `"label=folder with spaces"`. Up to 24 labels of 1 to 31 ASCII characters: a letter or a
digit first, then also dots, dashes and underscores. Keep personal data out of the labels. The interval is 1 to 30
seconds; the default is 2, which is as often as a reader should read. Sound alerts only new problems, and is off until
it is chosen in the window.

- One reading exits with 0 when there are no active alerts, 1 when there are, and 2 for options it cannot use. `--watch`
  and `--gui` run until Ctrl+C. In JSON, `alerts` are the active alerts, `new_alerts` the ones new since the last
  reading and `cleared_alerts` the ones gone; the first reading counts every alert as new.
- A reading is current only while the owner's snapshot is under 30 seconds old by the calendar clock and by the
  machine's steady clock both. Otherwise it is unknown, with the reason, or stopped after an orderly end, and every
  reading that is not current is an alert. Do not copy the file to another machine.
- The status does not say whether an inbox is read. `presence published` means the address was published, not that
  messages are fetched: a `serve` that cannot read its inbox shows no alert for as long as the service takes its
  presence. The owner's log says it.
- An owner writes its first snapshot before its listeners have started, and that reading gives the alert
  `owner starting`. An owner that was killed can read as running for up to 30 seconds. An owner that was replaced
  gives `owner replaced` for five minutes in a view that runs, with the count on its row; a single reading cannot see
  an earlier owner. `stopped` speaks of the last owner that ran with `--monitor`, not of every owner there is.
- A status format this version does not know reads as `unsupported_version`. A home that cannot be shown gives
  `monitor_error` for that home and does not stop the others.
- The window's graph keeps up to 120 readings in memory: outbox entries that wait, and carried messages that wait for a
  receipt. A line breaks where a reading failed. No graph shows delivery, coverage or who can be reached.
- `sends` counts the local transport calls that returned in this owner process. A place in a queue or a handover to a
  modem is no receipt from the recipient, and a fresh reading is never proof that a message arrived. A new owner
  starts with new counts.
- The counts carry no partner names, ids, addresses, keys or message text. Local activity and its times can still be
  private: keep the folders and any JSON you redirect private.

## Tests

The tests are in the aamio-python repository, `tests/test_monitor_*.py`, and run with its suite.

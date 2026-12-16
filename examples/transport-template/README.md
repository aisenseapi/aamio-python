# An aamio transport in Python

`loopdemo` carries frames between two UDP ports on **one computer**. Use it to
build a transport under [contract 3](https://aamio.at/docs/addons#transports).
The core owns the home, keys, sealed envelopes, fragmentation and receipts.
The child process sees opaque frames and two configured ports. It needs only
the Python standard library. It has no account, cloud service or device to set up.

## Install and test

In this directory, use Python 3.10 or later and a fresh virtual environment.
On Windows activate it with `.\.venv\Scripts\Activate.ps1` in PowerShell.
On Linux or macOS use `source .venv/bin/activate`.

```bash
python -m venv .venv
# Activate the environment, then run the following two commands.
python -m pip install ".[test]"
python -m pytest -q tests
```

The tests use the installed package. Reinstall after edits, or use
`python -m pip install -e ".[test]"` while developing. For a quick local check
run `python -m pytest -q tests/test_transport.py`. To see two real Python hosts
exchange sealed messages in both directions, including one larger than a
frame, run `python -m pytest -q tests/test_host.py -k sealed_round_trip`.
This test uses fresh temporary homes, allocates its own ports, binds the
test partners to the transport and keeps the online inbox offline. It checks
the text, signing key, hash and receipt as well as decryption.

## See it from the command line

In the same virtual environment, select a **fresh test home** first.
Use a separate terminal so the settings stay local to the exercise.

```bash
export AAMIO_HOME="$(mktemp -d)/home"
aamio addon list
aamio addon enable loopdemo
aamio transport here loopdemo
aamio addon disable loopdemo
```

In PowerShell replace the first line with
`$env:AAMIO_HOME = Join-Path $env:TEMP ([guid]::NewGuid().ToString())`.
Look for `loopdemo:48101` in the list named `here`. The command starts the
process briefly and stops it again. A busy port can give an empty address
until the port opens.

For a pair, use separate homes and keep both hosts running. Set the two
environment variables before starting each host. Use distinct decimal ports
from 1024 to 65535.

| Host | AAMIO_LOOPDEMO_PORT | AAMIO_LOOPDEMO_PEER | Address |
| --- | ---: | ---: | --- |
| A (defaults) | 48101 | 48102 | `loopdemo:48101` |
| B | 48102 | 48101 | `loopdemo:48102` |

Enable the transport in each home. For existing test partners called
`alice` on B and `bob` on A, bind with
`aamio transport bind bob loopdemo --address loopdemo:48102` on A and
`aamio transport bind alice loopdemo --address loopdemo:48101` on B.
A binding routes messages over this transport even when the peer is absent.
The test above is the shortest way to exercise both sides without setting
up partners by hand.

## Follow one frame

1. The entry point in `pyproject.toml` lets the core find
   `src/aamio_loopdemo/aamio-addon.json`. The manifest names the Python start
   module and declares the two settings. A process begins with `hello` from
   the host and answers `describe`. A probe opens no socket and waits for
   `stop` or EOF.
2. The live process binds only to `127.0.0.1`. It reports `status` with
   `state=up`, then `ready` with its address, `credit=1` and `sends_read=0`.
   Each control line is one UTF-8 JSON object ending in LF. Keep stdout for
   these lines and stderr for diagnostics.
3. A `send` for the configured peer or for `null` gives that peer exactly
   one datagram. Its wire format is the three ASCII bytes `LD1` followed by
   1 to 1200 bytes. Only the pipe uses unpadded base64url. Other destinations
   produce `bad_address`. Other sources, bad prefixes, empty frames and
   oversized datagrams are dropped. A valid datagram produces `received`.
4. `sent` means the local UDP socket accepted the frame. A closed peer can
   still lose it. Only the core can confirm delivery. Each `send` counts in
   `sends_read`, including errors. Only a fresh `ready` grants room. The
   host computes `credit - (written - sends_read)` when lines cross. Writes
   here are nonblocking, so a later `cancel` has no queued work to remove.
5. On `stop` or EOF, the listener closes the port and the process exits.

Loopback constrains reach. Ports and prefixes do **not** authenticate a peer.
UDP exposes frame bytes, lengths and timing to anyone able to observe the
traffic. Use the core's sealed profile and verify partner keys. No received
data is interpreted as a command or printed as a diagnostic.

## Test a port outage

The process reports `down` once while a port is unavailable, withholds
credit and retries the **socket** every 250 ms. On recovery it reports
`up` followed by a fresh `ready` with the same running count. After 60 s of
continuous `down`, it is the **host** that stops the process. A new process
starts its count at zero.

| Python host | Expected result of the same outage tests |
| --- | --- |
| 0.7.16 | Reproduces the old limit. Three such stops in ten minutes can leave this transport stopped. |
| 0.7.17 with the retry fix | Starts a new process after 1, 5, 30, 60 and then 120 s, repeating 120 s while needed. A gap of at least 600 s between outage stops resets the delay. Real crashes still have their own stop limit. |

Install each host in its own environment, e.g.
`python -m pip install "aamio==0.7.16" ".[test]"` or
`python -m pip install /path/to/aamio-python ".[test]"` for a local checkout.
Run `python -m pytest -q tests` in each. A pass on 0.7.16 confirms the
previous limit. Use the fixed host for automatic recovery.

The ordinary outage tests advance the host clock while using real child
processes and an occupied port. To repeat the field case in real time
(about 4½ minutes per environment), run this separately.

```bash
AAMIO_LOOPDEMO_REALTIME=1 python -m pytest -q -s tests/test_host.py -k realtime
```

```powershell
$env:AAMIO_LOOPDEMO_REALTIME = "1"
try { python -m pytest -q -s tests/test_host.py -k realtime }
finally { Remove-Item Env:AAMIO_LOOPDEMO_REALTIME }
```

## Adapt it

- Copy this directory. Rename the distribution, package directory, entry
  point, `NAME`, medium, start module, environment variables and tests
  together. Keep the manifest and package version in sync. The example is
  marked private to avoid accidental publication.
- Replace the socket code in `hear`, `listen` and `send` in
  `src/aamio_loopdemo/transport.py`. Set real frame limits, rate estimates,
  addressing, permissions and metadata visibility in the description and
  manifest. The advertised rates here are illustrative.
- Keep the host tests. If the medium queues frames, bound the queue,
  advertise actual credit, honour deadlines and implement cancellation
  before writing to the device. Never infer a receipt from a successful
  local write. Let the core decide when to resend.

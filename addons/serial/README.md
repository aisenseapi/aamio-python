# aamio-serial

aamio over a serial port: a transport under contract 3. Two machines can then
exchange aamio messages without aamio.at between them and without a network,
over whatever a serial port reaches:

- **straight to another aamio**, over a cable between two serial ports, or a
  pair of radio modules that pass on what they are given
- **through a modem** that supports one of the serial protocols, over LoRa,
  Zigbee, ESP-NOW or something else

The transport is a dumb pipe. The core seals each message for its recipient,
signs it, counts it and receipts it; the transport only moves frames. It does
not know what is at the other end of the port, so the port, the largest frame
and the speed are settings.

## Straight to another aamio

Join the two ports with a cable that crosses the data lines, or put a radio
module that passes bytes on as they are on each port. On each machine, in
PowerShell, with the other machine's key from `aamio whoami` there:

```powershell
pip install aamio-serial
aamio addon enable serial
$env:AAMIO_SERIAL_PORT = "COM5"
$env:AAMIO_SERIAL_BAUD = "9600"
$env:AAMIO_SERIAL_DIRECT = "1"
aamio partner add other KEY_OF_THE_OTHER
aamio transport bind other serial
aamio serve
```

In bash the same lines set the variables with `export AAMIO_SERIAL_PORT=/dev/ttyUSB0`.
In PowerShell, `set NAME=value` makes a variable of the shell and not of the
environment, so nothing reaches aamio. The variables are set in the shell that
runs `aamio serve`, `aamio send` or `aamio read --wait`: the core passes a
transport only the variables its manifest lists, taken from its own
environment.

With `AAMIO_SERIAL_DIRECT=1` no modem answers. The transport writes
`RX <frame>` itself, which the other end reads as a frame heard, and a frame is
sent when it is written and its time at the rate has passed. Left out, the rate
is what the port's own speed carries: at 9600 baud the line carries 960 bytes a
second, and about seven tenths of them are the frame's, so 672. A radio module
that sends more slowly than its port takes needs `AAMIO_SERIAL_RATE` set to
what the air carries, or frames are written into a module that is still
sending.

## Through a modem

```powershell
pip install aamio-serial
aamio addon enable serial
$env:AAMIO_SERIAL_PORT = "COM8"
$env:AAMIO_SERIAL_MAX_FRAME = "255"
$env:AAMIO_SERIAL_RATE = "60"
aamio partner add other KEY_OF_THE_OTHER
aamio transport bind other serial
aamio serve
```

The largest frame and the rate are the modem's. Left out they are 64 bytes and
200 bytes a second, which the smallest and the slowest of the modems these
lines were made for take. The rate also spaces the frames: a modem answers
`TXOK` when it has a frame, not when the air has carried it, so the next frame
is given to it only when the one before has had its time at the rate. Set it to
what the medium carries, and lower when a modem loses frames without a `TXERR`.
Numbers that have carried aamio:

| Medium | `AAMIO_SERIAL_MAX_FRAME` | `AAMIO_SERIAL_RATE` | Other |
|---|---|---|---|
| LoRa, 125 kHz, SF9 | 255 | 60 | the same on both sides: the radio sends one way at a time and listens before it sends, and at 200 the core asked again while the answer still waited for a free channel |
| ESP-NOW | 240 | 20000 | `AAMIO_SERIAL_LINK_ACK=1` when the modem waits for the acknowledgement |
| Zigbee, one command a frame | 64 | 2000 | |

### Modem lines

Each line ends in LF. A CR before LF is allowed. A frame is base64url without
padding. Both protocols accept `RX <frame> [meta]` from the modem. The decoded
frame must start with the two bytes `AF` and have 10 to
`AAMIO_SERIAL_MAX_FRAME` bytes. The host ignores optional RX metadata, such
as signal strength. Brackets below denote optional fields. Terminal words
match exactly. For example, `TXOKAY` is modem chatter.

| Protocol | Host requests transmission | Modem accepts | Modem reports failure |
|---|---|---|---|
| `legacy` (default) | `TX <frame>` | `TXOK [meta]` | `TXERR [reason]` |
| `tagged` | `TXID <id> <frame>` | `TXOKID <id> [meta]` | `TXERRID <id> [reason]` |

A positive modem answer reports local handoff to the medium. Set
`AAMIO_SERIAL_LINK_ACK=1` only when the firmware actually waits for a
link-layer acknowledgement before answering. In either case, only the
recipient's signed receipt confirms delivery of the aamio message. A timeout
returns `send_failed` even when the modem may already have sent the frame.

### Legacy modems and outstanding answers

Legacy firmware must return exactly one terminal answer per `TX`, in order.
The host allows one outstanding transmission. Before writing it, the host
records that an answer is owed. Later frames wait until the old `TXOK` or
`TXERR` arrives, also after a timeout and on a port that went away and came
back. The old answer releases the port for another frame. The original
timed-out attempt keeps its failure result.

While the port is open, incoming `RX` frames can still be read.
`AAMIO_SERIAL_LATE` controls when the transport reports a missing answer as
link down. The transport goes on waiting.

### A modem that refuses every frame

Three refusals in a row, `TXERR` or `TXERRID`, say that the medium does not
reach the other end, as when the radio link is gone while the port is here.
The transport says down with the modem's reason and gives no room until the
core starts it again, after 1, 5, 30 and 60 seconds and then every 120
seconds. While it is down, a message that waits uses none of its tries; each
start the modem still refuses uses two, so the core's 30 tries last about 40
minutes of refusals. The message goes at the first start after the link is
back, up to about three minutes later. Whichever ends first sets the limit:
the tries, or the session's lifetime, 600 seconds unless the profile says
otherwise. Past the lifetime the receiver answers that it did not store the
message, and it can be sent again as a new one; with the tries used it ends
unknown. A `TXOK` starts the count again. This needs aamio 0.7.20 or later.

### An answer a legacy modem never gives

A modem that restarts in the middle of a `TX`, as one whose power dips when it
sends, never answers that `TX`. The transport cannot tell that from an answer
that is only late, and while it waits, nothing goes out.

The core ends that wait. It starts a transport again when it has given no room
for a minute. The new start finds the record of the owed answer, waits for it
for `AAMIO_SERIAL_ANSWER` seconds on the open port, and then takes it as
lost. About a minute and a half after an answer that never came, frames go
again with nothing to do by hand, and the core sends the message that was on
its way again. After three such stops in ten minutes the core leaves a
transport down until aamio is started again, as it does with any transport.

The record is an empty file `serial-pending-<digest>` in the transport's
working directory, where the digest is the SHA-256 of the configured port
string. The answer removes it, and so does a new start that has waited.

**What this leaves open.** An answer that comes after it was taken as lost is
let go when no frame waits. One that comes just after the next `TX` was
written is taken for that frame's, in both directions. An old `TXOK` makes a
frame the modem refused reported sent, and an old `TXERR` makes a frame that
went reported failed. For either, the modem must give the old answer later
than the `AAMIO_SERIAL_ANSWER` seconds it has, counted again from the new
start, and in the moment between the next `TX` and its answer. The core takes
no message as arrived on a `TXOK`, only on the recipient's signed receipt, and
sends again what has none. A message whose frame went although it was
reported failed is then sent twice, and the recipient's core takes it once.
Tagged mode closes this: there an answer names its attempt.

### Tagged modems

Set `AAMIO_SERIAL_PROTOCOL=tagged` only with firmware that implements both
tagged terminal replies. The host generates a fresh ID of 32 lowercase
hexadecimal characters for every attempt, including a retry of the same
frame. The modem copies that exact ID into its single terminal reply. The
ID travels only between host and modem. It adds no bytes to the radio frame,
changes no recipient keys or receipts, and leaves `RX` unchanged.

Only a terminal reply bearing the active attempt's ID can complete it. A
timeout or disconnect retires the ID. Once the port is available another
attempt can use a fresh ID, even after a process restart. Late, duplicate
and untagged replies cannot acknowledge a new attempt. There is no automatic
downgrade to legacy. An incompatible modem can therefore time out every
request. Direct cable mode (`AAMIO_SERIAL_DIRECT=1`) rejects `tagged` because
there is no modem to answer.

## Settings

The manifest declares these variables, and the core passes them on:

| Variable | Meaning |
|---|---|
| `AAMIO_SERIAL_PORT` | the serial port, as `COM8` or `/dev/ttyACM0`, or a pyserial URL as `socket://127.0.0.1:7070` |
| `AAMIO_SERIAL_BAUD` | its speed, 115200 if left out |
| `AAMIO_SERIAL_MAX_FRAME` | the largest frame in bytes, 10 to 65535, 64 if left out |
| `AAMIO_SERIAL_RATE` | bytes a second the medium carries. Left out: 200 through a modem, and what the port's speed carries straight |
| `AAMIO_SERIAL_DIRECT` | `1`: the port is a line straight to another aamio, and no modem answers |
| `AAMIO_SERIAL_PROTOCOL` | modem protocol, `legacy` by default. Select `tagged` only with compatible firmware and direct mode off. |
| `AAMIO_SERIAL_ANSWER` | seconds the modem has to answer a transmission, 1 to 25, 12 if left out |
| `AAMIO_SERIAL_LATE` | in legacy mode, seconds after a `TX` before a missing reply triggers link-down status, greater than `AAMIO_SERIAL_ANSWER`. Defaults to twice that value. The transport still waits for the reply. |
| `AAMIO_SERIAL_LINK_ACK` | `1`: the modem returns a positive terminal answer only once the medium confirmed the frame. Not with `AAMIO_SERIAL_DIRECT` |
| `AAMIO_SERIAL_VISIBLE` | who sees that frames go: `range` (a radio, if left out), `local` (a cable) or `operator` |
| `AAMIO_SERIAL_DTR`, `AAMIO_SERIAL_RTS` | `on` or `off`: the line is set so before the port opens. Left out, the driver decides |

A setting the transport cannot start with, as a frame size out of range, ends
it with a line on standard error that names the variable. A port that does not
open is said once, and tried again every five seconds. A port that goes away,
as a modem pulled from USB, is reported. The transport takes frames again
when the port is back and any outstanding reply has been accounted for.

On Linux a serial port belongs to a group, usually `dialout`, and a user outside
it cannot open the port: the status then says `Permission denied`.
`sudo usermod -aG dialout $USER`, and a new login, gives the user the port.

`AAMIO_SERIAL_DTR` and `AAMIO_SERIAL_RTS` are for boards whose USB serial
restarts the chip when these lines change: set both `off`. Other boards send
nothing until DTR is on.

## What it does not do

- **It counts no airtime.** A radio's rules for the band, as how much of an
  hour it may send, how strongly and with what licence, are the modem's and
  yours to keep. The manifest says `radio` among what the add-on uses, since a
  modem may be one.
- **It hides nothing the medium shows.** With a radio, everyone in range sees
  that frames go, how big they are and when. What the frames say, only the
  recipient reads, since the core seals them.
- **It has no addresses.** A frame goes to everyone the modem or the line
  reaches. A frame for somebody else is let go by the core of whoever hears it.
- **One port for each home.** Two modems on one machine need two homes.
- **A frame that comes back with the bytes it was sent with** within thirty
  seconds is taken for an echo on the line and let go.

## Where it runs

Python on Windows, macOS and Linux, with [pyserial](https://pypi.org/project/pyserial/),
which pip brings with it. It needs aamio 0.7.6 or later. aamio-php and aamio-js
have no serial transport; they list it and do not run it.

## Tried

`tests/test_transport_serial.py` in aamio-python runs the transport as its own
process against a modem on 127.0.0.1, spoken to as the core speaks to it: a
probe, every setting, a frame sent, refused and never answered, an answer that
comes late and one that comes later than twice its time, a line of talk that
begins as an answer does, what the modem hears and says, a cancel, a stop, an
echo, and a port that does not open or goes away and comes back. The tests
also hold an old reply across a disconnect and a restart of the transport
process: a legacy start waits for the old reply as long as the modem has to
answer and then takes it as lost. Tagged tests distinguish previous and
current attempts, including retries of the same frame.
`tests/test_transport_serial_service.py` exercises sealed messages between
two homes through a pair of modems and over a direct line. With a terminal
answer dropped, it checks through the core that a legacy modem is back after
one restart of the transport, and that a tagged modem never stops.

The modems in the November 2026 field tests spoke the legacy lines over LoRa,
Zigbee and ESP-NOW. The rate and size examples above come from those tests.
Tagged firmware still needs verification on each physical modem.

`tests/test_transport_serial_pty.py` runs the transport on a real tty: a pty
opened by its name through pyserial's own port class, as `/dev/ttyUSB0` is, with
the other end played as a modem and as a cable. Frames both ways, a line that
comes in two pieces, noise and 240 000 bytes without the end of a line, a modem
that refuses and one that says nothing, DTR and RTS set, and a port that goes
away and comes back under its name. It has run on Linux, under WSL, with
Python 3.10. It is written for macOS as well and has not been run there, and
Windows has no pty.

That is the port code of the operating system, and no hardware. With
hardware, aamio-serial 0.1.2 ran in the field tests of 10 December 2026,
through a modem on a development board for each medium: LoRa, ESP-NOW and
Zigbee with the numbers in the table above, and Bluetooth LE. A cable between
two machines with no modem has not been tried.

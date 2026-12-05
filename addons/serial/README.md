# aamio-serial

aamio over a serial port: a transport under contract 3. Two machines can then
exchange aamio messages without aamio.at between them and without a network,
over whatever a serial port reaches:

- **straight to another aamio**, over a cable between two serial ports, or a
  pair of radio modules that pass on what they are given
- **through a modem** that speaks four lines, whatever radio it drives: LoRa,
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
$env:AAMIO_SERIAL_RATE = "200"
aamio partner add other KEY_OF_THE_OTHER
aamio transport bind other serial
aamio serve
```

The largest frame and the rate are the modem's. Left out they are 64 bytes and
200 bytes a second, which the smallest and the slowest of the modems these
lines were made for take. Numbers that have carried aamio:

| Medium | `AAMIO_SERIAL_MAX_FRAME` | `AAMIO_SERIAL_RATE` | Other |
|---|---|---|---|
| LoRa, 125 kHz, SF9 | 255 | 200 | |
| ESP-NOW | 240 | 20000 | `AAMIO_SERIAL_LINK_ACK=1` when the modem waits for the acknowledgement |
| Zigbee, one command a frame | 64 | 2000 | |

### The lines a modem speaks

Each line ends with a line feed, and a carriage return before it is ignored. A
frame is base64url without padding.

| Line | From | Meaning |
|---|---|---|
| `TX <frame>` | the transport | send this frame |
| `TXOK ...` | the modem | the frame was handed to the medium |
| `TXERR <why>` | the modem | it was not, and why |
| `RX <frame> ...` | the modem | a frame it heard |

- What follows `TXOK`, and what follows the frame of an `RX`, is the modem's
  own, as a signal strength. The transport does not read it.
- The transport gives the modem one frame at a time, and the modem answers each
  `TX` with one `TXOK` or `TXERR`, within `AAMIO_SERIAL_ANSWER` seconds.
- Any other line is the modem's own talk. It goes to the log, at most 20 lines
  a minute. An answer is the whole first word: `TXOKAY` is talk.
- An `RX` comes in only when it holds a frame as contract 3 makes them: 10
  bytes or more, `AF` first, and no larger than `AAMIO_SERIAL_MAX_FRAME`.

### What an answer can say, when it names no frame

The lines do not say which `TX` an answer is for, so the transport ties an
answer to a frame by order alone: one frame, its answer, the next frame.

- **An answer in time** is the answer to the frame that was given.
- **No answer in time.** The frame is said not sent, with `send_failed`: the
  modem may have sent it all the same. No frame is given to the modem until
  that answer has come, so an answer that comes late is the late frame's and
  not the next one's. What the modem hears meanwhile still comes in.
- **A late answer.** `AAMIO_SERIAL_LATE` is when the transport says `down`
  for an answer that is missing, twice `AAMIO_SERIAL_ANSWER` if left out. It
  goes on waiting, and says `up` when the answer has come and the port is
  open.
- **A port that went away and came back.** The modem may still hold the
  answer, so the transport waits for it on the port that is open again, and
  says so. With no answer owed it takes frames at once.
- **A transport that is started again.** The frame without an answer is
  written down, see below, so a new start knows an answer is owed. It waits
  for it for `AAMIO_SERIAL_ANSWER` seconds on the open port, then takes it as
  lost and gives frames again.

What the transport says of a frame is what the modem said of it. Whether the
other aamio got the message is said by its signed receipt, which the core
reads, and never by a `TXOK`.

### An answer the modem never gives

A modem that restarts in the middle of a `TX`, as one whose power dips when it
sends, never answers that `TX`. The transport cannot tell that from an answer
that is only late, and while it waits, nothing goes out.

The core ends that wait. It starts a transport again when it has given no room
for a minute, and the new start waits `AAMIO_SERIAL_ANSWER` seconds more and
then takes the answer as lost. About a minute and a half after an answer that
never came, frames go again, with nothing to do by hand, and the core sends
the message that was on its way again. After three such stops in ten minutes
the core leaves a transport down until aamio is started again, as it does with
any transport.

What is written down: before a `TX` is written, the transport makes an empty
file `serial-pending-<sha256>` in the folder the core gives it, where the
suffix is the SHA-256 of the port setting. The answer removes it, and so does
a new start that has waited. A line straight to another aamio has no answers
and no file.

**What this leaves open.** An answer that comes after it was taken as lost is
let go when no frame waits. One that comes just after the next `TX` was
written is taken for that frame's. So for a frame the modem refused to be
said sent, the modem must give the old answer later than the
`AAMIO_SERIAL_ANSWER` seconds it has, counted again from the new start, and
in the moment between the next `TX` and its answer. What that can do is say
`sent` of one frame that did not go: the core takes no message as arrived on a
`TXOK`, only on the other side's signed receipt, and sends again what has
none. Answers that name their frame would close this, and these four lines
have no place for a name.

## Settings

The manifest declares these variables, and the core passes them on:

| Variable | Meaning |
|---|---|
| `AAMIO_SERIAL_PORT` | the serial port, as `COM8` or `/dev/ttyACM0`, or a pyserial URL as `socket://127.0.0.1:7070` |
| `AAMIO_SERIAL_BAUD` | its speed, 115200 if left out |
| `AAMIO_SERIAL_MAX_FRAME` | the largest frame in bytes, 10 to 65535, 64 if left out |
| `AAMIO_SERIAL_RATE` | bytes a second the medium carries. Left out: 200 through a modem, and what the port's speed carries straight |
| `AAMIO_SERIAL_DIRECT` | `1`: the port is a line straight to another aamio, and no modem answers |
| `AAMIO_SERIAL_ANSWER` | seconds the modem has to answer a `TX`, 1 to 25, 12 if left out |
| `AAMIO_SERIAL_LATE` | seconds after a `TX` before a missing reply triggers link-down status, greater than `AAMIO_SERIAL_ANSWER`. Defaults to twice that value. The transport still waits for the reply. |
| `AAMIO_SERIAL_LINK_ACK` | `1`: the modem says `TXOK` only once the medium confirmed the frame. Not with `AAMIO_SERIAL_DIRECT` |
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
process, let an answer never come, and run that as `aamio serve` runs it: the
core starts the transport again, and the message that was on its way arrives.
`tests/test_transport_serial_service.py` sends a sealed message each way
between two homes through the core's carrier: through two modems that hear each
other, and straight over a line, also one that echoes.

The four lines are the ones the modems of the field tests in November 2026
speak, for LoRa, Zigbee and ESP-NOW, and the numbers in the table are from
those tests.

`tests/test_transport_serial_pty.py` runs the transport on a real tty: a pty
opened by its name through pyserial's own port class, as `/dev/ttyUSB0` is, with
the other end played as a modem and as a cable. Frames both ways, a line that
comes in two pieces, noise and 240 000 bytes without the end of a line, a modem
that refuses and one that says nothing, DTR and RTS set, and a port that goes
away and comes back under its name. It has run on Linux, under WSL, with
Python 3.10. It is written for macOS as well and has not been run there, and
Windows has no pty.

That is the port code of the operating system, and no hardware: aamio-serial
has not yet been tried with a physical modem, a cable or a radio module.

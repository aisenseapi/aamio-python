# Changelog

aamio-serial, the add-on. Dates are the day the version was committed; it is
tagged on release, and the two are the same day. Every entry says what changed
for somebody using it.

## 0.1.0 - 2026-12-05

- The first version: aamio over a serial port, as a transport under contract 3.
  It is the general part of the three transports the field tests of November
  2026 ran over LoRa, Zigbee and ESP-NOW, which spoke the same lines to their
  modems and differed in a few numbers.
- **Through a modem:** a frame goes out as `TX <frame>`, is sent when the modem
  says `TXOK` and not sent when it says `TXERR` or nothing, and each
  `RX <frame>` from the modem comes in when it holds a frame. The largest
  frame, the rate and the time the modem has to answer are settings.
- **Straight to another aamio** with `AAMIO_SERIAL_DIRECT=1`: over a cable, or a
  pair of radio modules that pass on what they are given. The transport writes
  `RX <frame>` itself, and the rate left out is what the port's speed carries.
- **A late answer is not taken for the next frame's.** The lines do not say
  which `TX` an answer is for, so after a `TX` that got no answer in time, no
  frame is given to the modem until that answer has come, also on a port that
  went away and came back. `AAMIO_SERIAL_LATE` is when a missing answer is
  said as `down`.
- **An answer the modem never gives does not stop the transport for good.**
  The frame without an answer is written down, so a transport that is started
  again knows an answer is owed: it waits for it for `AAMIO_SERIAL_ANSWER`
  seconds and then takes it as lost. The core starts a transport again when
  it has given no room for a minute, so frames go again about a minute and a
  half later, with nothing to do by hand. The README says what this leaves
  open.
- **An answer is the whole first word.** `TXOKAY` is the modem's own talk.
- **A frame cancelled before it was given to the modem is not sent,** and the
  transport stops at once also while a frame waits for the modem.
- **A port that does not open or goes away is said,** tried again, and gives
  room again when it is back and no answer is owed. When the port is back and
  an answer is still owed, the status says that.
- **An echo is let go:** a frame that comes back with the bytes it was sent
  with.
- **The modem's own talk goes to the log,** at most 20 lines a minute.
- The manifest lists every variable the transport reads, and `serial` and
  `radio` as what it uses. The transport counts no airtime.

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
- **A late answer is never taken for the next frame's.** The lines do not say
  which `TX` an answer is for, so after a `TX` that got no answer in time, the
  next frame waits until that answer has come or as long again has passed.
- **A frame cancelled before it was given to the modem is not sent,** and the
  transport stops at once also while a frame waits for the modem.
- **A port that does not open or goes away is said,** tried again, and gives
  room again when it is back.
- **An echo is let go:** a frame that comes back with the bytes it was sent
  with.
- **The modem's own talk goes to the log,** at most 20 lines a minute.
- The manifest lists every variable the transport reads, and `serial` and
  `radio` as what it uses. The transport counts no airtime.

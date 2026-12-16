# Changelog

aamio-serial, the add-on. Dates are the day the version was committed; it is
tagged on release, and the two are the same day. Every entry says what changed
for somebody using it.

## 0.1.4 - 2026-12-16

- **A modem that refuses every frame is a medium that is down.** Three refusals in a row, `TXERR` or `TXERRID` in
  tagged mode, say the medium does not reach the other end, as when the radio link to it is gone while the port is
  here. The transport says down with the modem's reason, before it answers that frame, and gives no room until the core
  starts it again, which it does with the pauses of a reported outage. In field round 3 on 16 December 2026 a message
  used all its tries in about a minute and ended unknown, while a message on the other side, where the port itself was
  gone, waited queued and went when the link came back. Now a message uses none of its tries while the transport is
  down, and two at each start the modem still refuses, so the core's 30 tries last about 40 minutes of refusals. It
  goes at the first start after the link is back: in the field 40 seconds later, after 322 seconds without the link,
  and up to about three minutes with the longest pause. Whichever ends first sets the limit: the tries, or the
  session's lifetime, 600 seconds unless the profile says otherwise. Past the lifetime the receiver answers that it did
  not store the message, and it can be sent again as a new one; with the tries used it ends unknown. A `TXOK` starts
  the count again. Needs aamio 0.7.20, which counts frames waiting for room from
  the last answer.

## 0.1.3 - 2026-12-15

- **A port is closed once, and never while the modem waits for it.** On Windows a send whose frame had gone through
  could end with a traceback from the serial driver as the port was closed, `'NoneType' object has no attribute
  'hEvent'`: in the field test over Bluetooth of 15 December 2026 it was 7 of 20 confirmed sends. The reader, a failed
  write and the stop could each close the same handle, and close it while they held the modem's lock. Now one of them
  takes the handle, and only if it is still the open port, so an old write error cannot close a port opened again
  since, and closes it after letting go of the lock.

## 0.1.2 - 2026-12-14

- **Through a modem, the next frame waits for this one's time at the rate.** A
  modem answers `TXOK` when it has the frame, not when the air has carried it,
  and 0.1.1 gave it the next frame at once. A modem that sends on without
  waiting then loses frames without a `TXERR`: in the field test of 9 December
  2026 half the frames from a Zigbee modem on a C6 to one on an H2 were lost.
  Now a frame is given to the modem only when the one before has had
  `len(frame) / AAMIO_SERIAL_RATE` seconds since it was written, as straight to
  another aamio already. Set the rate to what the medium carries.
- **The table says 60 bytes a second for LoRa at SF9, not 200,** the same on
  both sides. The radio sends one way at a time and listens before it sends. At
  200 the core on a CardputerZero asked for a session again while the answer
  from the other side still waited for a free channel, and gave up after 30
  seconds; at 60 it waits longer, and the handshake was done in 25 seconds (the
  field test of 8 December 2026). The rate left out is still 200.

## 0.1.1 - 2026-12-05

- **A cancel that comes while a frame is being made ready holds it back.** The
  transport looked for a cancel once, before it recorded the answer a frame
  would owe, and a cancel that came after that look and before the write was
  kept and then not heeded: the frame went and was reported sent. The last
  look is now right before the frame is handed to the driver. A cancel before
  it gets `cancelled`, nothing is written, and the record of an owed answer
  goes. One after it comes as the frame is sent, and the outcome answers it,
  as contract 3 says. A cancel never waits for the driver, so a stop that
  comes next is read at once.
- The README says what a late answer of a legacy modem can do in both
  directions: an old `TXOK` can make a refused frame reported sent, and an old
  `TXERR` can make a frame that went reported failed.

## 0.1.0 - 2026-12-05

- The first version: aamio over a serial port, as a transport under contract 3.
  It is the general part of the three transports the field tests of November
  2026 ran over LoRa, Zigbee and ESP-NOW, which spoke the same lines to their
  modems and differed in a few numbers.
- The default legacy modem protocol uses `TX <frame>`, `TXOK`, `TXERR` and
  `RX <frame>`. The largest frame, rate and answer timeout are configurable.
  A timeout reports failure with an unknown transmission outcome. Only the
  recipient's signed receipt confirms delivery of the message.
- **Straight to another aamio** with `AAMIO_SERIAL_DIRECT=1`: over a cable, or a
  pair of radio modules that pass on what they are given. The transport writes
  `RX <frame>` itself, and the rate left out is what the port's speed carries.
- Legacy mode keeps one transmission outstanding and records it before
  writing to the modem. A missing terminal reply holds later transmissions,
  also on a port that went away and came back. `AAMIO_SERIAL_LATE` controls
  link-down reporting.
- **An answer a legacy modem never gives does not stop the transport for
  good.** A transport that is started again with a reply owed waits for it
  for `AAMIO_SERIAL_ANSWER` seconds and then takes it as lost. The core
  starts a transport again when it has given no room for a minute, so frames
  go again about a minute and a half later with nothing to do by hand. The
  README says what this leaves open, and tagged mode closes it.
- Compatible modems can opt into `AAMIO_SERIAL_PROTOCOL=tagged`. Each
  `TXID <id> <frame>` carries a fresh 32-character lowercase hex ID.
  `TXOKID <id> [meta]` and `TXERRID <id> [reason]` complete only the
  matching attempt. Retiring a timed-out or disconnected attempt lets a new
  one proceed without waiting for an old reply. The ID stays on the
  host-to-modem link. Direct mode rejects this setting and the host never
  falls back to legacy.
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

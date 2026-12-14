# Changelog

aamio-qrcast, the add-on. Dates are the day the version was committed; it is
tagged on release, and the two are the same day. Every entry says what changed
for somebody using it.

## 0.5.0 - 2026-12-14

- **Knocking on a signed card:** a signed card seen gives the card and its proof as text, in `signed`, and says in
  `knock` how whoever made it is knocked on: `aamio poke send --card CARD --proof PROOF` (`aamio_poke_send` with
  `card` and `proof` over MCP), after which `aamio poke pair` can make the two partners. A card that came without a
  signature that fits it says the way by its write address instead. `knock` is said only to a core that has those
  commands, which the core says of itself when it asks, so with an older core the answer is as it was. The way by
  hand, `aamio partner add` and `aamio transport bind`, is still said in `bind`. The same in all three runtimes.

## 0.4.0 - 2026-11-30

- **Signed cards:** `show-signed CARD PROOF` (`aamio_addon_qrcast_show_signed` over MCP) shows a card from
  `aamio scope card` and its proof as two codes side by side, drawn on this machine. Over MCP only the runtime's own
  signed card is shown. A card seen says whether it came signed: `signature` is `verified` when a proof seen with it
  fits it, `invalid_proof` when one does not, and `unverified` without one, and `signed_by` names the key when it is
  verified. Verified says that whoever holds the key made the card, not whose key it is. A card without its proof
  reads as before, and `scan` looks three seconds more for the proof of a card with a key. Needs PyNaCl, which aamio
  needs already, to check the proof.

## 0.3.0 - 2026-11-28

- Needs Python 3.11 and Pillow 13.0 or newer. Pillow 12.3 and older carry security advisories in decoders this add-on
  uses, GIF and JPEG among them, and Pillow 13.0, the first without them, needs Python 3.11. Python 3.10 reached the end
  of its life in October 2026. On Python 3.10, pip keeps qrcast 0.2.1.
- A picture is opened by the decoder of the format its first bytes name, PNG, JPEG, GIF or WebP, and by no other.
- The limit of 10 MiB holds when the reader is called as a library too, not only from the command line.

## 0.2.1 - 2026-11-27

- The examples, the help and the manifest name the documentation address `00:00:5E:00:53:01` for Bluetooth
  instead of a real adapter's. Nothing else changed; the number is the same in all three runtimes.

## 0.2.0 - 2026-11-19

- The card is Earshot's card of 0.5.0: `--via` (`via` over MCP) names the
  media you prefer answers over, a transport's medium alone or with where you
  are reached on it, and a card that names one carries your public key, from
  `--key` on the command line and the runtime's own over MCP. Over MCP each
  medium gets where this machine is reached on it from the runtime's own
  transports. Only qrcast 0.2.0 and earshot 0.5.0 and newer read such a card;
  without `--via` and `--key` it is the card earlier versions made. Needs
  aamio 0.7.1.
- A card seen with media and a key says how to bind a transport to it, with
  `aamio partner add` and `aamio transport bind`, with `--address` when the
  card says where, and binds nothing itself.
- Over MCP the reader names the transport to bind: the first medium on the
  card that one of this machine's transports carries, under that transport's
  name, so nobody has to know which transport carries which medium. When none
  does, it says so. On the command line TRANSPORT stands for it, as before.
- Over MCP a medium whose transport on this machine gives no address, as
  sound, goes on the card alone, and the note says why rather than what to
  put right.

## 0.1.3 - 2026-11-14

- ffmpeg and the opener of a picture start by their full path, from the
  folders `PATH` names by a full path and never from the working directory:
  `open` on macOS and `xdg-open` on Linux. winget's link folder is looked in
  only through a `LOCALAPPDATA` that is a full path. `shutil.which` is not used
  for this, since on Python 3.10 it still looks in the working directory first
  on Windows.

## 0.1.2 - 2026-11-12

- An unknown call says something that is not a name as JSON, as the editions
  for PHP and Node say it. It was written in Python's own form.
- A card whose time is far ahead is read on Windows. A card takes a time of
  up to eleven digits, and the answer says until when it is good. Past the
  year 3000 Windows could not write that date, so `read`, `scan` and `show`
  stopped with an error where they had an answer, and anyone can show such a
  code to the camera.

## 0.1.1 - 2026-11-09

- When aisenseapi.com answers but cannot do the work, with a 503 or a 429, or
  cannot be reached, the code is made or the picture read is done on this machine as before, and the
  answer now says that the card or picture had gone to aisenseapi.com with the request,
  or may have. 0.1.0 said nothing went to it, also when aisenseapi.com had
  the whole card or picture before it answered 503. `fallback.sent` is `yes` when
  aisenseapi.com answered and `maybe` when the connection failed.
- A timeout or a cut connection while aisenseapi.com's answer is read falls
  back to the local engine like any other failure. 0.1.0 let the error out of
  the add-on, and the call failed with nothing done.
- `show --out` writes the whole file or nothing: a file the disk could not take
  to the end is removed again, and the answer is `out_not_written`, so the same
  name can be given again.
- A card is judged by the clock when its frame or picture was read, not when
  the call began, so a card that runs out during a scan of up to a minute is
  turned down.
- A camera that stops giving pictures during `scan`, unplugged or taken by
  another program, is `camera_failed` with exit code 5. 0.1.0 answered
  `nothing_seen`, as if the scan had run its time and seen no code.

## 0.1.0 - 2026-11-09

- The first version. `aamio addon qrcast card`, `show`, `read` and `scan`, and the
  MCP tools aamio_addon_qrcast_show, aamio_addon_qrcast_read and aamio_addon_qrcast_scan.
  A card carries the write address of a scope, exactly 20 characters, and
  never a key: the earshot add-on's card, with its time limit. The code is made
  on this machine, at error correction level M with a quiet zone of four
  modules, and drawn as PNG, SVG or text; zxing-cpp reads pictures and camera
  frames here. aisenseapi.com makes and reads the code when engine aisense is
  asked for, and is never sent a frame from the camera. On contract 2 of
  aamio's add-ons, and it needs aamio 0.6.27 or later.

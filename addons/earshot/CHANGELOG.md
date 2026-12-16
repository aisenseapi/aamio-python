# Changelog

aamio-earshot, the add-on, called aamio-sound up to 0.2.0. Dates are the day the version was committed; it is
tagged on release, and the two are the same day. Every entry says what changed
for somebody using it.

## 0.9.1 - 2026-12-16

- **earshot-link 0.2.1 gives `pw-play` raw PCM** when it plays through it on Linux, as
  when PortAudio has no speaker because PipeWire holds it. 0.2.0 sent the samples
  without `--raw`, PipeWire read them as a file with a header and stopped, and the
  transport played nothing: in field round 3 on 16 December 2026 a message on a
  CardputerZero waited 484 seconds and was not sent. Cards are WAV files with
  their header and play as before.

## 0.9.0 - 2026-12-15

- **Hop, a method that keeps reading through the echo of a room**, in the Python edition: `--method hop`
  on `broadcast`, `broadcast-signed`, `listen` and `decode`, and `method: "hop"` over MCP. One of 16 tones
  per symbol and three sets of tones in turn, Reed-Solomon (15,9) with interleaving, and CRC16. The card
  and its proof both play in the audible band, as one WAV of about 41 seconds, so `listen` and `decode`
  take up to 60 seconds for hop; the other methods keep 40. Hop is local only: the aisense engine and the
  higher bands are refused before anything is recorded or sent. Cards keep fsk as the default. In the
  field test of 15 December 2026 a tone-hopping modem came through both ways in the room, while fsk came
  through once in one direction and chirp and afsk not at all.
- **earshot-link 0.2.0 sends its frames with hop by default** in the audible band. High and ultrasound keep
  fsk, and `AAMIO_EARSHOT_METHOD=fsk` reaches a peer with an older version. Both ends must use the same
  method, and the status says which is in use. A frame is at most 128 bytes, about 24 seconds of sound.
- **earshot-link plays through `pw-play`, `paplay` or `aplay` on Linux** when PortAudio has no speaker, as
  on a CardputerZero whose speaker PipeWire holds. An output that was chosen is never changed.
- The Node and PHP editions take the same manifest and refuse hop by name, as they refuse chirp, afsk and ook.

## 0.8.0 - 2026-12-15

- **Listening as the sound arrives:** `listen --engine live`, or `engine: live` over MCP, reads the microphone in
  blocks of a tenth of a second and reads the card from them in memory on this machine, with no recording made and
  nothing sent. It ends as soon as it has a card without a key, or a signed card and its signature, or at `--seconds`.
  The answer is the one a recording read with `local` gives, and a card counts as expired 120 seconds after its time,
  as with a recording. While it listens it writes `earshot-live: listening` and `earshot-live: unverified` to standard
  error; aamio 0.7.14 shows them when the command ends. In the Python edition only: the Node and PHP editions take the
  same manifest and refuse `live`, saying so.
- **Choosing a sound:** `--method chirp`, `afsk` or `ook` on `broadcast`, `broadcast-signed`, `listen` and `decode`
  (`method` over MCP) makes or reads the card with one of the newer methods of aisenseapi.com's audio_encode, made and
  read the same here with the local engine, byte for byte. A signed card and its proof take 22.8 seconds with chirp or
  afsk, against 30.3 with fsk; with ook they would take 43.6, so that pair is refused before anything plays. fsk stays
  the default, and both sides have to use the same method: a listener finds the band by itself, not the method. The new
  methods check each frame with CRC32, which says that a frame came through whole, not who sent it; only the proof
  makes a card verified. In the Python edition only, like live listening: the Node and PHP editions refuse the other
  methods and say so. The card, its proof and earshot-link are as in 0.7.0.

## 0.7.0 - 2026-12-14

- **Knocking on a signed card:** a signed card heard gives the card and its proof as text, in `signed`, and says in
  `knock` how whoever made it is knocked on: `aamio poke send --card CARD --proof PROOF` (`aamio_poke_send` with
  `card` and `proof` over MCP), after which `aamio poke pair` can make the two partners. A card that came without a
  signature that fits it says the way by its write address instead. `knock` is said only to a core that has those
  commands, which the core says of itself when it asks, so with an older core the answer is as it was. The way by
  hand, `aamio partner add` and `aamio transport bind`, is still said in `bind`. The same in all three runtimes.
- earshot-link says when it reads the sound slower than it comes. Sound more than five seconds behind the reading is
  let go, and a packet in it is lost; until now that was counted and never said, so frames went missing with nothing
  to show why. A status line now says how much sound was let go, at most once a minute, and the command line writes
  it to standard error with the transport's other lines. Reading takes about a twentieth of a second of work for each
  second of sound on a desktop of 2020, so it is said on a machine many times slower, or one busy with other work.

## 0.6.0 - 2026-11-30

- **Signed cards:** `broadcast-signed CARD PROOF` (`aamio_addon_earshot_broadcast_signed` over MCP) plays a card from
  `aamio scope card`, then its proof in the band above the card's, made on this machine: about 30 seconds in all.
  A listener that takes the first band with a packet in it hears the card in its band as before. A card heard says
  whether it came signed, as qrcast's does: the band above the card's is read on this machine for the proof,
  whichever engine heard the card. Many speakers and microphones lose the band above, and the card is then heard as
  unverified. A card in ultrasound has no band above it and is not played signed. Over MCP only the runtime's own
  signed card is played. Needs PyNaCl, which aamio needs already, to check the proof.
- **`listen` records 40 seconds by default, up from 30:** a signed card and its proof take about 30 seconds, so a
  listener that started more than a few seconds before them heard the card alone. `--seconds` (`seconds` over MCP)
  still takes 5 to 40.

## 0.5.1 - 2026-11-27

- The examples, the help and the manifest name the documentation address `00:00:5E:00:53:01` for Bluetooth
  instead of a real adapter's. Nothing else changed; the number is the same in all three runtimes.

## 0.5.0 - 2026-11-19

- earshot-link keeps back a frame the core cancels before its first tone and
  answers it cancelled, as contract 3 says; before, it played the frame all
  the same and said sent. The cancel is heard all through the quiet before
  the first tone, also once the frame no longer gives way to others. A frame
  whose first tone has played is played whole, since a packet cut short is
  noise to whoever hears it.

- A card can name the media the one who plays it prefers answers over, with
  `--via` (`via` over MCP), in order and at most three: internet, or the
  medium of a transport, as lan or bt. A card that names a medium other than
  internet carries their public key, from `--key` on the command line and the
  runtime's own over MCP, so a listener can bind that transport to it. Only
  earshot 0.5.0 and newer reads such a card; without `--via` and `--key` the
  card is the one earlier versions made, byte for byte.
- A medium on a card can carry where the one who plays it is reached on it,
  as their transport says it: `bt:00:00:5E:00:53:01`. Over MCP the card takes
  it from the runtime's own transports, and the model names the media alone;
  on the command line `aamio transport here` shows it. Nothing here knows a
  medium, so a transport made later is carried the same way. Needs aamio
  0.7.1.
- A card heard with media and a key says how to bind a transport to it, with
  `aamio partner add` and `aamio transport bind`, with `--address` when the
  card says where, and binds nothing itself. A key with the shape of a scope's
  key or a read key is refused, as an address of that shape always was.
- Over MCP the listener names the transport to bind: the first medium on the
  card that one of this machine's transports carries, under that transport's
  name, so nobody has to know which transport carries which medium. When none
  does, it says so. On the command line TRANSPORT stands for it, as before.
- Over MCP a medium whose transport on this machine gives no address, as
  sound, goes on the card alone, and the note says why rather than what to
  put right.

## 0.4.0 - 2026-11-17

- earshot-link, a transport under contract 3 over sound, in a package of its
  own beside the scope card: `aamio addon enable earshot-link`, then
  `aamio transport bind PARTNER earshot-link`. Each frame is one Earshot
  packet, made and read on this machine. The air is shared and half duplex:
  a frame is played when the band is quiet, after a short random wait, and the
  transport listens through the quiet its packet begins with and stops there
  when someone else begins. The audible band is the default;
  `AAMIO_EARSHOT_MODE` chooses `high` (14 to 16.2 kHz) or `ultrasound`. What
  is heard is read there and then and written nowhere. Over sound a challenge and its answer take about a minute,
  so bind with a profile whose window is 480 seconds.
- A stream reader reads what a microphone hears packet after packet, each
  where it ends, as the codec reads one recording, and stays exact over hours.
- aamio 0.7.0 or newer, which has the transports.

## 0.3.4 - 2026-11-14

- Every program starts by its full path, from the folders `PATH` names by a
  full path and never from the working directory, however `PATH` names it:
  a recorder or a player, and on Windows only an `.exe`. A lookup that found
  the installed `sox` was followed by a start by the bare name, which Windows
  looks for in the working directory first, so a `sox.exe` there ran in place
  of the installed one. `shutil.which` is not used for this, since on Python
  3.10 it still looks in the working directory first on Windows.

## 0.3.3 - 2026-11-12

- An unknown call says something that is not a name as JSON, as the editions
  for PHP and Node say it. It was written in Python's own form.
- A card whose time is far ahead is heard on Windows. A card takes a time of
  up to eleven digits, and the answer says until when it is good. Past the
  year 3000 Windows could not write that date, so `listen`, `decode` and
  `broadcast` stopped with an error where they had an answer, and anyone
  within earshot can play such a card.

## 0.3.2 - 2026-11-09

- When aisenseapi.com answers but cannot do the work, with a 503 or a 429, or
  cannot be reached, the sound is made or read is done on this machine as before, and the
  answer now says that the card or recording had gone to aisenseapi.com with the request,
  or may have. 0.3.1 said nothing went to it, also when aisenseapi.com had
  the whole card or recording before it answered 503. `fallback.sent` is `yes` when
  aisenseapi.com answered and `maybe` when the connection failed.
- A timeout or a cut connection while aisenseapi.com's answer is read falls
  back to the local engine like any other failure. 0.3.1 let the error out of
  the add-on, and the call failed with nothing done.
- `broadcast --out` writes the whole WAV or nothing: a file the disk could not
  take to the end is removed again, and the answer is `out_not_written`, so the
  same name can be given again.
- A card heard by `listen` is judged by the clock when the recording ended, not
  when listening began, so a card that runs out while the microphone is open is
  turned down.
- A WAV with the WAVE_FORMAT_EXTENSIBLE header over 16-bit PCM, as many
  recorders write it, is read. It goes to aisenseapi.com with the same samples
  under the plain PCM header, the one aisense reads.

## 0.3.1 - 2026-11-09

- The README says how to enable the add-on under its new name, `aamio addon enable earshot`.
  0.3.0 still said enable sound, which is no longer there, and opened with the
  old name.

## 0.3.0 - 2026-11-09

- aamio-sound is now aamio-earshot: the package, the command `aamio addon
  earshot` and the MCP tools aamio_addon_earshot_broadcast,
  aamio_addon_earshot_listen and aamio_addon_earshot_decode. Install it with
  `pip install aamio-earshot` and enable it with `aamio addon enable earshot`.
  The card, the sound and the two engines are those of 0.2.0.

## 0.2.0 - 2026-11-08

- Two engines. `--engine local` (engine over MCP) makes and reads the sound on
  this machine, with a port of aisense's own implementation of aisense-audio-v2: the same sound byte for byte, read the same way, and
  neither the card nor the recording leaves the machine. aisense stays the
  default. When aisenseapi.com cannot be reached, the work is done here instead,
  and the answer says so with engine local and a fallback. Every answer says
  which engine did the work.

## 0.1.1 - 2026-11-08

- A card says until when it is good, t= in Unix seconds: an hour after it is
  made, unless `--valid-for` (valid_for over MCP) says otherwise, 60 to 86400
  seconds or 0 for no end. A listener turns down a card past its time as
  `expired`, exit code 3, with two minutes for clocks that differ, so a
  recording played again later is not taken for a fresh card. The time is not
  signed: a new scope for each occasion is still what stops someone who
  re-encodes the sound. 0.1.0 does not read a card with t, and says so.
- On Windows, the answer when nothing records says how to get SoX: winget
  install ChrisBagwell.SoX.

## 0.1.0 - 2026-11-08

- The first version. `aamio addon sound card`, `broadcast`, `listen` and
  `decode`, and the MCP tools aamio_addon_sound_broadcast,
  aamio_addon_sound_listen and aamio_addon_sound_decode. A card carries the
  write address of a scope, exactly 20 characters, and never a key. The sound
  is made and read by aisenseapi.com. On contract 2 of aamio's add-ons, and it
  needs aamio 0.6.27 or later.

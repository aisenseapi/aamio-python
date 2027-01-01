# Changelog

aamio-files, the add-on. Dates are the day the version was committed. Every
entry says what changed for somebody using it.

## 0.6.0 - 2027-01-01

- `--ready` on `send` and `receive`: either end can start first. The sender asks whether the partner is receiving before
  it offers anything: at once, again after 1, 3 and 5 seconds and then every fifth second, for 30 seconds or `--timeout`
  when that is shorter. The receiver answers a question that came after it started. Up to 0.5.2 an offer that came
  before the receive started was passed over, and the sender waited out its time.
- No ready answer means no offer and no upload. The program says who did not answer and within how many seconds, and
  ends with 2. The same command can be run again.
- The question and the answer are two new small frames, `ready_request` and `ready`, sealed and signed like the others.
  They carry the format, the transfer's ID and the file's SHA-256, and no name, content or storage reference. A ready
  answer is no consent: the owner's rules, the question on the terminal and `--allow-storage` decide as before.
- Both ends need `--ready`. A receiver with `--ready` declines an offer that comes without a question and says why, and
  that sender is told at once. A receiver without it, or with 0.5.2 and older, does not answer the question, so that
  sender offers nothing.
- A receiver that has answered waits at least ten seconds more for the offer. A sender that starts again is answered in
  place of the one that went away. An inbox that is renewed during the wait is heard as the old one was.
- In the handshake the service has five seconds for each request, and a question or an answer it gave no answer to is
  made again at the next turn. One request that never came through would otherwise hold the sender past its 30 seconds,
  with the other questions unasked.
- Without `--ready` everything is as in 0.5.2, and files go to and come from 0.5.2 and older as before. `--ready` is for
  inbox transfers and channels over HTTPS: not with `--v2`, and not for a partner bound to a local transport.
- `send_file` and `receive_file` take `ready=True`. A send that got no ready answer raises `NotReady`, which is a
  `Refused`.

## 0.5.2 - 2026-12-24

- The encrypted copy of a file over 16 KiB no longer stays in AiSense Storage for a day. The sender deletes it when the
  partner has answered that the file is saved, or that it could not be, and the terminal says so. The same goes for a
  `custom` service that gives a `delete_token` with the upload.
- When no answer comes the copy is left until it expires, since the partner may still be fetching it.
- The token that deletes the copy stays in the program that sent the file. It is never sent to the partner, shown, logged
  or saved.
- A deletion that is not confirmed changes neither the transfer nor its exit code. The terminal says why, and that the
  copy may remain until it expires. The log has two new events, `object_deleted`, and `deletion_unconfirmed` with the
  reason.
- WebDAV and a shared folder are yours to clean up, as before.
- Files go to and come from 0.5.1 and older as before. The sender does the deleting, so it is the sending end that needs
  this version.

## 0.5.1 - 2026-12-23

- The program speaks English. Its questions, messages and help were Norwegian up to 0.5.0. The exit codes, the events in
  `--log` and what goes on the wire are the same, so a script that reads those needs no change. One that waits for words
  on the terminal does, and so does one that reads the words in the log's `rule` and `detail`.
- The questions end with `[y/N]`. Type `y`, `yes` or `ja` and press Enter to agree. Case and surrounding spaces or tabs
  do not matter. Enter alone, any other answer and EOF decline. Separate prompts explain saving, downloading, allowing
  an upload after acceptance and sending a receipt for an identical file. Storage permissions and automatic rules are
  unchanged.
- An answer needs its Enter. 0.5.0 also took a `ja` from input that ended right after the word, as `printf ja` gives
  through a pipe. That is a no now, and `echo ja` is still a yes to an ordinary offer.
- A yes piped from Windows PowerShell 5.1 counts. In a window that is UTF-8 it puts an invisible byte order mark before
  what it pipes, and that made the answer a no.
- A break in the connection no longer ends a transfer that is waiting. When the connection fails, or something on the way
  answers with HTTP 5xx, the program says so once, asks again with growing pauses and goes on when the answer comes, until
  `--timeout` runs out. Up to 0.5.0 one such answer stopped the wait at either end, also when the file was already saved.
- A folder given as the file to send is refused in plain words and with exit code 2 on Linux and macOS, as in the Node and
  PHP editions. It was `[Errno 21] Is a directory` and exit code 1.
- The format-1 vectors give the reasons of the accept rules in English. Check another edition, or a copy of the browser
  core, against the vectors of its own version.
- The guide in the package's README is in English.
- Files go to and come from 0.5.0 and 0.4.6 as before.

## 0.5.0 - 2026-12-21

The first stable release since 0.4.6. What it changes for somebody who has 0.4.6:

- A file over 16 KiB and up to 16 MiB goes through storage both partners approve (format 3). It is encrypted on the
  sender's computer, and the key goes sealed to the partner. The storage is AiSense Storage unless you choose a
  compatible API, WebDAV, a shared folder or `off`. A partner with 0.4.x takes files up to 16 KiB as before.
- Did the word that the file was saved not come? Send the same file again: a partner that has it answers at once.
  And a name another file has in the receiver's folder is declined before anything is sent.
- Format 2 resumes a transfer of up to 1 MiB over a sealed local transport, when both ends choose `--v2`. It is in this
  edition only.
- It installs beside aamio 0.7.16 or later in the 0.7 series.
- Nothing changes since 0.5.0a6.

## 0.5.0a6 - alpha, 2026-12-20

- An offer is declined at once when another file in the folder has its name, and the terminal says why. Before this the
  whole content was sent first, up to 16 MiB through the storage or minutes over a radio, and refused as it was saved.
  Both programs end with 2 now, as for any other no, where they ended with 1. Nothing is overwritten, as before.
- The pre-releases 0.5.0a3 to 0.5.0a5 were made without what 0.4.5 and 0.4.6 changed, and have it from here on: the
  program writes UTF-8 wherever its output goes, also on a pipe on Windows, and the format-1 vectors are in the
  package as `aamio_files/format1.json`.
- The three editions still send each other every format they share, 0.5.0a5 and the stable 0.4.6 included.

## 0.5.0a5 - alpha, 2026-12-20

- A file over 16 KiB and up to 16 MiB can go to a partner through storage both of you approve (format 3). It is
  encrypted on your computer, and the key goes sealed to the partner. Choose AiSense Storage (the default), a
  compatible API, WebDAV, a shared folder or `off`.
- Did the word that the file was saved not come? Send the same file again. A partner that has it answers at once, and
  nothing is uploaded.
- The same pre-release is out for Node and PHP, and the three send format 3 to each other. Format 2, for resuming over
  a local transport, is still in this edition only.
- Format 1 and format 2 are unchanged.

## 0.4.6 - 2026-12-17

- The program `aamio-files` writes UTF-8 wherever its output goes. On a pipe on Windows its Norwegian words came out in
  the locale's code page, as "Send �n liten fil" to a reader of UTF-8, where the console and the Node and PHP
  editions gave UTF-8.
- The format-1 vectors ship in the package, as `aamio_files/format1.json`, so whoever installs it can check another
  edition or a copy of the browser core against them without fetching anything. `vectors/make_format1_vectors.py`
  writes the same bytes there and to `vectors/format1.json`, and a test says when either is no longer what this
  edition writes.
- The same number as the Node edition's 0.4.6, whose browser core gains `entryOf`, and the PHP edition's.

## 0.4.5 - 2026-12-17

- The same number as the Node edition, which gains `aamio-files/core` for a browser, and the first PHP edition. The
  Python edition does not change: the file format, the add-on and the `aamio-files` command are as in 0.4.4.
- Format 1 is written down as vectors, `vectors/format1.json`, which this edition writes with
  `vectors/make_format1_vectors.py`: the names it takes, the offers it inspects and makes, the frame it finds in a
  message, the data packets it stores or refuses and the rules it decides. The Node and PHP editions and the browser
  core are held to the same file, and a test here says when the file is no longer what this edition writes.

## 0.5.0a4 - alpha, 2026-12-16

- A pause with `--pause-after`, and a `status` that says the transfer can go on (`partial`), leave the receiver
  waiting for `status` and `resume` until its own `--timeout`, as a sender that stops without a word does. Both sent
  `finish`, so the receiver closed, and `status` and `resume` got code 4 until a new receiver was started (field round
  3, 16 December 2026).

## 0.5.0a3 - alpha, 2026-12-15

- Requires aamio 0.7.16 or newer for local send deadlines. The optional Files v2 protocol supports paused transfers,
  status, verified resume and previewed one-way copies on a sealed binding. Format 1 remains the default.
- Require the full spelling of `--single-attempt` on resume as well as send and sync. The option limits
  local retransmission. It cannot retract a message already handed off.
- Request a damaged or missing staged block again on status or resume. Give recovery guidance on quota.
- Exercise abrupt worker termination, lost replies, real quota boundaries and mixed versions locally.

## 0.4.4 - 2026-12-15

- It installs beside any aamio from 0.7.10 in the 0.7 series (`aamio>=0.7.10,<0.8`). 0.4.3 asked for `<0.7.13`, so
  the next core, 0.7.13, would have made pip take the core back again, as 0.4.2 did with 0.7.12. The add-on still
  checks before anything is sent that the core has what it uses, and says so when it has not. The file format and the
  `aamio-files` command are unchanged.

## 0.4.3 - 2026-12-15

- It installs beside aamio 0.7.10, 0.7.11 or 0.7.12 (`aamio>=0.7.10,<0.7.13`),
  so the core's 0.7.12, with `aamio --home DIR files ...`, does not make pip
  take the core back. The file format and the `aamio-files` command are
  unchanged.

## 0.4.2 - 2026-12-14

- Install the add-on with `python -m pip install aamio-files`. Both the
  terminal command and the aamio add-on are part of the same distribution.
- It installs beside aamio 0.7.10 or 0.7.11 (`aamio>=0.7.10,<0.7.12`). It
  asked for exactly 0.7.10, so beside 0.7.11 pip took the core back to 0.7.10,
  and `aamio status` with it. The installation instructions and the message for
  an incompatible core name both tested versions. The file format is unchanged.

## 0.4.1 - 2026-12-14

What the field test of 9 December 2026 found, over aamio.at, the local network,
Bluetooth, Zigbee, LoRa and ESP-NOW, the field round of 10 December with a
build of it over the same media, and the short round of 11 December. Offered
for download at aamio.at, as 0.2.1 is, and it needs aamio 0.7.10.

- **An offer that came before the receiver started is passed over, and said.**
  A receiver took an offer left from an earlier round and waited 300 seconds for
  a file its sender had given up on, while the new offers went unanswered. Now
  what the inbox or channel holds when `receive` starts marks the line: the
  service's count of the thread over HTTPS, and what waits in the home over a
  transport, so no clock is asked. The sender can offer again.
- **The terminal host runs wherever the core runs the add-on:** enabled in the
  home, or named in `AAMIO_ADDONS` as a checkout is. It asked only for an
  installed and enabled distribution before.
- **The add-on's refusals are said in Norwegian on the terminal,** as
  «Velg en vanlig fil på høyst 16384 byte.» The add-on itself still answers
  agents in English, over MCP too.
- **Over a transport the time said is the time the frames take on the medium,**
  at the rate the transport gives, and nothing more: «rammene bruker minst 49 s
  på mediet». 0.4.0 said how long the core waits for a send, with its slack, as
  an estimate, and after 9 December that was called the least a transfer takes.
  Over LoRa on 10 December a file of 1 KiB took 69 seconds against «minst 280 s»
  and one of 16 KiB 431 against «minst 986 s», and 8 KiB was stopped by the
  limit of 600 seconds at «minst 612 s». `--max-seconds` is held against the
  frames' time now, so 16 KiB goes over LoRa at 60 bytes a second without it.
  The wait for the file and its receipt is still set by the core's wait for a
  send, and is at least three times it.
- **The receiver stays until the sender has the word that the file is saved.**
  Over a transport the core sends a message again until its receipt comes, but
  only while the program runs. `receive` wrote that the file was saved, waited
  as long as one send does and left with 0, and over LoRa the sender waited on
  for a word nothing sent again. It stays now until the partner's aamio has
  given its receipt, and says so. Without one within the wait it ends with exit
  code 4: the file is saved and checked, the word lies in the outbox and goes
  again the next time aamio runs in the home, and the terminal says how. The
  code is 4 too when something else stops the word once the file is saved, as
  tries used without a receipt, and the terminal says what; that was code 1,
  with no word that the file was saved. A decline waits for its receipt the
  same way. `send` lets the receipt for the receiver's last word go out before
  it stops the transport.
- **The reply address in the partner's signed offer is kept for the next send.**
  Grok received a file with `receive --open-channel` and then sent one back
  with `send --reply-to` to the address the offer named; it was refused here,
  since only `aamio read` bound that address to the partner, and receive never
  ran one. Now a verified frame from the partner binds the address it names to
  the partner's key and writes it down, as a read does. An address another key
  holds is not rebound. A home that cannot be written to still takes the file:
  the address is then bound for that command only, and a line says so, with
  `aamio read` as what binds it.
- **`receive` shows the reply address the offer named,** as `Svaradresse:`
  with the sender, so the owner has the address `send --reply-to` takes. In
  the short field round of 11 December the address was bound and never shown,
  and was read out of the home's archive of sent messages. Over a transport
  there is no reply address, and no such line.
- **A file the add-on will not offer ends the send with exit code 2,** as one
  the medium cannot carry does: a file over 16384 bytes, one that is no regular
  file, or a name the add-on does not carry. It ended with 1, the code an
  unclear delivery has, though nothing was sent either time, so a script could
  not tell the two apart (the field round of 10 December 2026).
- **What is said with code 4 no longer promises more than happens.** When the
  receipt for the word that the file is saved does not come, the word lies in
  the outbox and goes again the next time aamio runs in the home. The message
  said the sender would then have it. It has it only while its command still
  waits: once that has ended, its aamio turns the word away, the session it
  went in being over there, and the core here gives it up. The message now
  says so, and that the sender then has to be told another way. The same for
  a decline that gets no receipt.
- **A log that stops taking lines no longer hides a file that was stored or
  delivered.** With `--log`, a line that could not be written went out of the
  command as an error. After the file was stored, the receiver then said
  nothing of the file it had and the sender never got the word; after the
  sender had the word, `send` ended with an error for a delivered file. Now
  the first line has to be written, or the transfer does not begin, as
  before, and a later line that cannot be written is said on stderr while the
  transfer goes on.
- **A frame passed over for its reply address is said.** A verified frame of
  the partner's that names a reply address this home has bound to another key
  is not answered, as before, and now a line says so, once for the address. The
  receiver waited on without a word, and with reply addresses kept from one
  command to the next that is no longer rare.
- **A frame the partner's aamio did not take is sent once more, and said.** A
  session over a transport lives 600 seconds unless the profile says otherwise,
  and an aamio that has started again takes nothing in a session from before.
  What comes in such a session is not stored, and the sender's aamio is told so.
  Neither side said anything: the sender waited for an answer until its timeout.
  The frame goes once more now, in a new session, with a line on the terminal;
  a second such answer for the same frame ends the transfer. Tries used without
  a receipt end the wait too, where it ran to the timeout.
- **What aamio here turned away of the partner's is said,** once: why, and
  whether the partner's aamio is told. The receiver waited for a frame its own
  aamio had refused.
- **A core too old for a transport is named before anything goes.** Run from a
  checkout beside aamio 0.7.9 from pip, a send over a transport stopped with
  `AttributeError` before the offer, and both called themselves 0.7.9. Now the
  terminal says that files over a local transport need aamio 0.7.10, which aamio
  is loaded and from which folder, and how to upgrade, before the transport is
  started. Over HTTPS nothing changes. A build of 0.7.10 from before 10 December
  is named the same way: it lacks what 0.4.1 asks of the transport service.

## 0.4.0 - 2026-12-09

Never offered for download: 0.4.1 followed it before it went out. It needs aamio 0.7.10,
which brings what it asks of the transport service. The wire format is unchanged.

- **A partner bound to a transport gets the file over it.** LoRa and ESP-NOW
  through aamio-serial, Bluetooth, the local network, TCP and sound: whatever
  `aamio transport bind` names, as `aamio send` reaches that partner, and never
  over HTTPS instead. 0.3.0 refused such a partner. The receiver runs the
  transport while it waits, and takes only the partner's sealed frames of this
  transfer: anything else that comes over it, a chat message too, stays for
  `aamio read`.
- **The sender stops before the offer when the medium cannot carry the file.**
  A message goes in at most 255 frames, so the frame size sets how much one
  message holds: with frames of 255 bytes, as for LoRa, a file of 16 KiB goes;
  with frames of 64, as for Zigbee and the default of aamio-serial, about 10,100
  bytes do. The limit of the profile the owner set with
  `aamio transport profile add NAME --max-content N` counts too, and a readable
  profile takes no file at all. Each refusal says the medium, the limit and the
  frame, exits with code 2 and sends nothing.
- **And when it would take longer than its owner allows:** `send --max-seconds S`,
  600 when not given, against an estimate from the transport's rate. The sender
  says the medium and the estimate before the offer, the receiver sees them at
  the question, and the wait for the file and its receipt is at least twice the
  estimate.
- `--channel`, `--open-channel` and `--reply-to` are for inboxes over HTTPS: given
  for a partner on a transport they stop the command with exit code 2.

## 0.3.0 - 2026-12-09

Never offered for download: 0.2.1 stayed the version at aamio.at until 0.4.1. The wire
format is the same as in 0.2.0 and 0.2.1, `body.data.files` version 1.

- **A receiver can take an offer by its owner's rules, with nobody at the
  keyboard.** `receive --accept-if name=rapport-*.txt,max-bytes=4096` or
  `--accept-if sha256=<64 hex>` answers in place of the question. A rule names
  the file or its SHA-256 and may bound its size; everything in one rule must
  hold, any one rule may accept, and an offer no rule fits is declined, never
  stored. A rule with neither name nor sha256, a name with anything but the
  characters of a file name and `*` and `?`, or a size over 16384 stops the
  command before anything starts. Without rules the owner is asked as before.
- **A channel of its own for one receive.** `receive --open-channel` opens a
  channel only the partner may write to and waits for the offer there; `--ttl`
  is its lifetime, 30 to 3600 seconds, 1800 when not given. With
  `--handover-to ADDRESS` its address goes there sealed and signed, as with
  `aamio board channel KEY --reply-to`; without it nothing is sent and the
  address is printed.
- **A channel that has ended says so, with exit code 3.** 0.2.1 stopped with
  exit code 1 and "Kunne ikke lese filkanalen (HTTP 410)" when the channel had
  expired, the same code as any other trouble. Now a channel or an inbox that
  has expired, been swept, or been replaced by another thread at its address
  ends the command with exit code 3, and the message says which it was and
  what to do: start again for the inbox, open a new channel for a channel.
- **A transfer that waits past the end of the inbox goes on.** The runtime
  gives the inbox a new address when less than three minutes of its hour are
  left, and 0.2.1 read the inbox it had started with to the end: a wait that
  outlasted it stopped with HTTP 410, while presence went on naming the old
  address. Now the transfer follows the runtime to the new inbox, publishes it
  in presence, asks for answers there, and reads the old one beside it until
  it ends, since a partner may have written there already.
- **The sender prints the transfer's id** beside the offer, as the receiver
  does, so the two sides can be matched.
- **`--log FILE` keeps a log of the transfer:** one JSON line per event with
  the time, the partner's local name and the first eight characters of its
  key, the transfer's id, name, size and SHA-256, and where a received file
  was stored. Never a key or what a file holds. Every line is flushed to disk
  before the transfer goes on, and on Linux and macOS a new log is readable by
  its owner only. Without `--log` nothing is written.

## 0.2.1 - 2026-12-09

- **A receiver waiting for a file can still be found after two minutes.** While
  it waits for an offer in its inbox, the receiver now publishes its presence
  again, every 60 seconds as the core does, and tries again after a failure. In
  0.2.0 it published once, when it started: the record lived 120 seconds while
  the receiver waited 180 by default, so a sender who looked the partner up
  late was told it was offline. Waiting on a channel taken from a poke, or for
  the receipt, publishes nothing.
- **It needs aamio 0.7.9, exactly.** It uses parts of the runtime that are not
  promised outside it (`_send`, `_read_entry` and `_bound_partner`), so the
  version is pinned.
- **It is offered at aamio.at, not on PyPI:** the wheel
  https://aamio.at/downloads/aamio-files/aamio_files-0.2.1-py3-none-any.whl,
  the source package beside it, and the sums of both in
  https://aamio.at/downloads/aamio-files/SHA256SUMS.txt.

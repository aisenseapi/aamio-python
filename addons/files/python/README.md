# aamio-files 0.6.0

Send a file to one verified aamio partner, and get a signed word back once it is saved and checked at the other end. Files up to 16 KiB go directly, sealed in a message. Larger files, up to 16 MiB, go through encrypted storage that both partners approve. The editions for Python, Node and PHP send each other both. This Python edition can also resume an interrupted transfer of up to 1 MiB over a sealed local transport, when both ends choose `--v2`.

**Files over 16 KiB.** A file of up to 16 MiB can go to an inbox partner through encrypted storage. Both partners must approve before upload. The default is [AiSense Storage](https://aisense.no/free-public-api-storage-api-endpoint). Choose `--big-files-storage custom|webdav|folder|off` to change it or turn it off. The partner needs 0.5.0a5 or later in Python or PHP, or 0.5.0-alpha.5 or later in Node. A partner with 0.4.x takes files up to 16 KiB.

```sh
python -m pip install aamio-files
aamio addon enable files
# Kari takes one file from Ola, and allows storage for this command. Start this one first.
aamio-files receive Ola . --allow-storage --accept-if "name=report.pdf,max-bytes=2097152"
# Ola sends to Kari
aamio-files send Kari report.pdf --allow-storage
```

Both partners register each other's confirmed public key with `aamio partner add NAME FULL_KEY` first. The settings and limits are in the section Larger files below.

**Terminal consent.** Both `aamio-files` and `aamio files` ask `Accept and save this file? [y/N]` for an ordinary offer without an automatic rule. Check the partner's key, file and destination. Type `y`, `yes` or `ja` and press Enter. Case and surrounding spaces or tabs do not matter. An empty line, any other answer or EOF declines. Versions before 0.5.1 ask in Norwegian and say `Skriv ja`: answer `ja` there.

With external storage, the sender permits upload **after** the recipient accepts. The recipient is asked to download via the named provider and save. If an identical file has already been verified, the question is only about sending a receipt. A piped reply cannot grant storage permission.

## Send a small file directly (format 1)

Kari waits for an offer from Ola in a folder that exists, for example the current one:

```sh
python -m aamio_files receive Ola .
```

Ola chooses Kari and a local file:

```sh
python -m aamio_files send Kari measurements.csv
```

Kari sees the key, the file and the destination, and types `y`, `yes` or `ja` to accept. Enter alone and any other answer decline the offer. The file goes as one message after the approval. When the same file is there from before, it is acknowledged again. When another file has the name, the offer is declined before anything is sent, and the file there is never overwritten. On Linux and macOS the receiving folder must support hard links. On Windows an atomic rename is used. The sender prints the transfer's ID with the offer, so the two sides can be compared. An offer that came before `receive` started, for example from a round the sender gave up, is skipped and mentioned in the output. The sender can send it again.

### Without a terminal: the owner's rules

A receiver that runs with nobody at the keyboard, for example an agent or a service, can get the owner's rules on the command line in place of the question:

```sh
python -m aamio_files receive Ola . --accept-if "name=report-*.txt,max-bytes=4096"
python -m aamio_files receive Ola . --accept-if "sha256=<64 hexadecimal characters>"
```

A rule has `name`, `sha256` or both, and may have `max-bytes` (0 to 16384 for a direct transfer, or up to 16777216 with external storage approved). `name` is a file name, or a pattern with `*` and `?`, and case matters. Everything in one rule must hold. `--accept-if` may be given more than once, and one rule that fits is enough. An offer no rule fits is declined and never saved. The output says which rule fits, or why none does. The offer comes only from the partner you chose, and the add-on has checked it before the rules are read. Keep the rules narrow: `sha256=` for one certain file, and a low `max-bytes` together with a pattern.

### Either end can start first: `--ready`

Without `--ready` the receiver must be waiting when the sender offers: an offer that comes before the receive started is passed over. With `--ready` at both ends the sender first asks whether the partner is receiving, and offers only when the answer has come. The two commands can be started in either order, within about 25 seconds of each other:

```sh
python -m aamio_files receive Ola . --ready --accept-if "name=report.pdf,max-bytes=16384"
python -m aamio_files send Kari report.pdf --ready
```

- The sender asks at once, again after 1, 3 and 5 seconds and then every fifth second, for 30 seconds or `--timeout` when that is shorter. The question is a small sealed and signed message with the transfer's ID and the file's SHA-256, and nothing else. No answer means no offer and no upload: the program says so and ends with 2, and the same command can be run again.
- The receiver answers a question that came after it started, and takes the offer that belongs to the question it answered last. Having answered, it waits at least ten seconds more for the offer.
- A ready answer says that the partner is waiting, and nothing more. The owner's rules or the question on the terminal decide about the file as before, and `--allow-storage` about storage.
- Both ends need `--ready`, and aamio-files 0.6.0 or later. A receiver with `--ready` declines an offer that comes without a question and says why on its terminal, and that sender is told at once. A receiver without `--ready` does not answer the question, so that sender offers nothing and ends with 2.
- For inbox transfers and channels over HTTPS. Not with `--v2`, and not for a partner bound to a local transport.

### A channel of its own for the receiver

`--open-channel` opens a new channel that only the partner can write to, and waits for the offer there:

```sh
python -m aamio_files receive Ola . --open-channel --ttl 900 --handover-to WRITE_ADDRESS
```

`--ttl` is the channel's lifetime, 30 to 3600 seconds, and 1800 when it is not given. With `--handover-to` the channel's address is sent sealed and signed to that write address, which must be confirmed for the partner, as `aamio board channel KEY --reply-to` does. Without `--handover-to` nothing is sent, and the address is only printed. AAMIO uses an address only when it comes in a signed message, so it must then be given in another way the partner can use. `--open-channel` cannot be used together with `--channel`.

### Continue on a channel from a poke

Ola can first run `aamio poke send --to Kari --text "May I send a file?"`. Kari uses `aamio poke list` and `aamio poke answer POST_ID --text "Yes"`. Ola runs `aamio read` and finds `reply_to` in Kari's verified answer. Kari finds the channel's local name in `aamio channel list`, as the one whose write address is the `reply_to` of that answer.

```sh
# Kari
python -m aamio_files --channel CHANNEL_NAME receive Ola .
# Ola
python -m aamio_files send Kari measurements.csv --reply-to WRITE_ADDRESS
```

Without `--reply-to` the sender looks for the partner's inbox through AAMIO presence. This uses AAMIO's HTTP(S) channels. The reply address from an answer to a poke must already be bound to the partner's key. Messages from others, or about other transfers, are left for an ordinary `aamio read`. The file program keeps a reading position of its own.

### Send a file back

`receive` prints the address the offer asked for answers at, on the line `Reply address:` right below the sender. The address is then bound to the partner's key in the home, so Kari can send a file back there at once, with no `aamio read` in between:

```sh
# Ola waits where the offer asked for answers: in the inbox, or with --channel CHANNEL_NAME before receive
python -m aamio_files receive Kari .
# Kari
python -m aamio_files send Ola answer.txt --reply-to REPLY_ADDRESS
```

If the home cannot be written to, the binding holds only for the command that took the offer. `receive` says so, and `aamio read` binds the address. Over a local transport there is no reply address, and the line is not printed.

### Over LoRa, Bluetooth and other local transports

When the partner is bound to a transport, with `aamio transport bind NAME TRANSPORT`, the file goes over it, as `aamio send` to that partner does, and never over HTTPS instead. No option is needed. Both must have bound each other, and the receiver must be running `receive` when the file is sent. While `receive` waits, it holds the home and the transport.

Before the offer goes, the sender checks three limits and stops with code 2 if one of them does not hold:

- **What the medium carries in one message.** A message goes in at most 255 frames, so the frame size sets the limit. With frames of 255 bytes, as for LoRa, a file of 16 KiB fits. With frames of 64 bytes, as for Zigbee and the default in aamio-serial, about 10100 bytes fit.
- **The profile's limit.** The one the owner has set with `aamio transport profile add NAME --max-content N` for the binding. A readable profile takes no files, because anyone who hears the medium could read them.
- **How long the frames may take.** The number is the time the frames of the file and of the three small messages take on the medium at the rate the transport states, and nothing more: no waiting for a turn, no answers from the core and no frames sent again. A transfer cannot go faster than that, and usually takes longer. The limit is 600 seconds, and the owner can raise it with `--max-seconds S` on `send`.

What is not a regular file, is larger than 16384 bytes or has a file name the add-on does not carry is stopped in the same way: before the offer, and with code 2.

The sender prints the medium and that number before the offer ("the frames take at least 49 s on the medium"), and the receiver sees the same at the question. Over LoRa at 60 bytes a second the number is about 50 s for 1 KiB, 120 s for 4 KiB and 403 s for 16 KiB, and in the field round of 10 December 2026 those files took 69 to 71, 138 to 141 and 425 to 431 s. Frames lost on a slow medium are sent again, and then it takes longer. The wait for the file and the receipt is not set by this number. It is at least three times what the core waits for a send of the same size over the medium, and `--timeout` when that is more.

**The receiver does not leave before the sender has the word that the file is saved.** Over a transport the core sends a message again until its receipt comes, but only while the program runs. `receive` therefore waits until the partner's aamio has acknowledged the word, and prints "Ola has acknowledged that the file is saved." If no receipt comes within the wait, `receive` ends with code 4: the file is saved and checked, and the sender may still be waiting. The message is then in the outbox and is sent again the next time aamio runs in the home, for example with `aamio read --wait 25`. It arrives only while the sender's command is still waiting. If that has ended, the sender's aamio does not take the message, because the session it went in is over there, and the sender must be told in another way that the file is saved. When the word is stopped for another reason after the file is saved, such as the tries being used up or the transport being down, the code is also 4, and the message says why. A decline waits for its receipt in the same way, and says so if it does not come. `send` lets the receipt for the receiver's last message go out before the transport stops.

**A message the partner's aamio did not take is sent once more.** A session over a transport lives for 600 seconds when the profile says nothing else, and an aamio that has started again takes nothing in sessions from before. A message that comes in such a session is not stored, and the sender's aamio is told. The add-on then sends it once more, in a new session, and says so. If it happens again with the same message, the transfer stops with code 1. When aamio on this side turns away a message from the partner, the terminal says why, once, and whether the partner's aamio is told.

`--channel`, `--open-channel` and `--reply-to` are for HTTPS only, and stop the command for a partner on a transport. What comes over the transport and is not a frame of this transfer is left for `aamio read`.

## Larger files

Both ends need 0.5.0a5 or later in Python and PHP, or 0.5.0-alpha.5 or later in Node. A partner with 0.4.x does not answer such an offer, and the sender is told when the wait is over. Ordinary files of up to 16 KiB still go directly. A partner on a local transport never uses external storage. With `--v2` Python can still resume a transfer of up to 1 MiB over a sealed local transport.

For files from 16385 bytes up to 16 MiB over the inbox the program proposes encrypted storage. Both partners must have chosen the same provider and be able to reach the same store. Check the partner, the host and the file on the terminal. The storage service can see IP addresses, sizes and times. The file is not uploaded until the receiver has accepted.

| `--big-files-storage` | Local setup |
| --- | --- |
| `aisense` | The default. [AiSense Storage](https://aisense.no/free-public-api-storage-api-endpoint) has quotas and keeps a file for 24 hours at most. The program asks for three downloads at most, and [deletes the file](#the-encrypted-copy-is-deleted) when the partner has answered. |
| `custom` | Set `AAMIO_STORAGE_URL` to the HTTPS base of an AiSense-compatible API. The program uses `POST /max_downloads/3` with one `multipart/form-data` field called `file`, with the file name `blob.bin`, `GET /{uuid}/sha256/{hash}`, and `POST /{uuid}/delete` to delete. |
| `webdav` | Set `AAMIO_STORAGE_URL` to an existing HTTPS folder that supports conditional PUT and GET. |
| `folder` | Set `AAMIO_STORAGE_DIR` on each machine to its own absolute path to the same shared folder. Dropbox or Google Drive can do the syncing. The receiver waits for the object to be complete, for as long as one download may take. |
| `off` | Turns external storage off. A file that is too large is refused. |

Choose with `AAMIO_BIG_FILES_STORAGE`, or override it for one command with `--big-files-storage`. For `webdav` and `custom` the value of the Authorization header can be given locally in `AAMIO_STORAGE_AUTHORIZATION`. Keep it secret. Use a fixed address without credentials, a query or a fragment. The program follows no redirects and no addresses from the partner. HTTP is allowed on 127.0.0.1 only, for testing.

One upload or download may take five sixths of `--timeout`, and 150 seconds at most: 150 with the default 180. A file of 16 MiB then needs a line of about 1 Mbit/s. Use the same `--timeout` at both ends.

Unattended use needs permission for the chosen partner. `--allow-storage` covers one command. The receiver also needs an `--accept-if` rule that fits. Start the receiver first, as in the example at the top.

Set `AAMIO_STORAGE_PARTNER_KEY` to one partner's confirmed, full public key to approve the configured provider in advance. Unset it to revoke the approval before the next command, and before you change the host or the provider. Choosing another provider on the command line needs a new approval. An object already uploaded stays where it is.

Only encrypted bytes are put in the store, with a random key used once. The reference and the key travel in a signed, sealed message. Protect the AAMIO home: ordinary reading of the inbox can archive decrypted messages locally. Use a private receiving folder of its own, outside anything that is synced.

Only `saved` from the partner confirms that the file was saved and checked. After a timeout the outcome is unknown. Run the same two commands again then. When the receiver has the file from before, with the same name, size and SHA-256, the consent is only about sending the receipt `saved`, and nothing is uploaded again. Otherwise the file is sent from the start when the receiver accepts the offer.

### The encrypted copy is deleted

With `aisense` and `custom` the sender deletes the encrypted copy as soon as the partner has answered that the file is saved, or that it could not be. The receiver has no part in it, so any version can be at that end. The terminal and the log say how it went:

```text
Received by Kari: measurements.csv  SHA-256 2f05…
The encrypted file is deleted from the storage service.
```

The service gives the sender a `delete_token` with the upload. It stays in the program that sent the file and goes back to that service alone: never to the partner, the terminal, the log or the AAMIO home. With `custom` it takes the place of `AAMIO_STORAGE_AUTHORIZATION` in that one request. The program asks once and waits for 15 seconds at most.

The copy may remain until it expires, after 24 hours in AiSense Storage, when

- no answer comes, or you stop the command before one has. The partner may still be fetching the file, so it is left. A later try does not delete it either,
- the service does not confirm the deletion: it gave no `delete_token`, it refused, or its answer did not come. The terminal says which, on standard error, and the log has the event `deletion_unconfirmed` with the reason. If only the answer was lost, the copy is gone all the same. The transfer and its exit code are as they were.

Clean up WebDAV and a shared folder yourself after use. The program deletes nothing there.

## Waits, exit codes and the log

While the receiver waits for an offer in the inbox, it renews the public presence record, so the partner can still find it after two minutes. A channel from a poke, chosen with `--channel`, uses the reply address the two agreed on.

The inbox lives for an hour, and the runtime gives it a new address when less than three minutes are left. When that happens while a transfer waits, the add-on reads both the new and the old inbox until the old one expires, and puts the new one in presence. What is sent after that asks for answers at the new one. A channel of its own, from a poke or from `--open-channel`, is not renewed, because a new channel has a new address the partner does not know.

A break in the connection does not end a wait. The program says `No answer from aamio` once for each break, asks again with growing pauses and goes on when the answer comes, until `--timeout` runs out. A message that breaks off while it is being sent is not sent again, since it may have arrived. The program then ends with 1, and you check the received file before a new transfer.

`--timeout 180` before `send` or `receive` sets the wait of each phase in seconds. The exit code is

- 0 when the transfer is done,
- 2 for a decline or a wrong command line, and with `--ready` for a partner that gave no ready answer, when nothing was offered,
- 3 when the channel or the inbox has ended at the service: expired, swept or replaced,
- 4 when the file is saved at the receiver and the sender has not acknowledged the word about it, over a transport only,
- 1 for any other error, or an unclear delivery.

With 3 and 4 the message says what to do next. If the receipt does not come after a send, check the received file before a new transfer. A script should read the exit code and the log rather than the words on the terminal, which may change between versions.

`--log FILE` before `send` or `receive` writes one JSON line for each event of the transfer to that file: the time, the event, the partner's local name and the first eight characters of the key, the transfer's ID, the file name, size and SHA-256, and where a received file was saved. Never a key or what the file holds. Each line is written to disk before the transfer goes on, and on Linux and macOS only the owner can read a new log. The first line has to be written, or the transfer does not start. When a later line cannot be written, the terminal says so and the transfer goes on, since the file may already be saved or delivered. Without `--log` no log is written.

## The add-on and the protocol

The add-on follows AAMIO's template and contract 2. `aamio addon files --help` shows `offer`, `inspect`, `pack` and `save`. These short, local operations run in processes of their own. The terminal program `aamio-files` comes in the same wheel, uses the enabled add-on and lets the ordinary runtime sign and seal. An agent can check an offer with the MCP tool `aamio_addon_files_inspect`.

On the wire it is `body.data.files` version 1: `offer → accept → data → saved`, with `decline`, `cancel` and `failed` for a decline or an interruption. An answer must have the right full sender key, transfer ID and SHA-256. The content and the name of the file are in the sealed message. The local runtime's ordinary archive settings apply. The receiver remembers how far it has handled offers, for each contact and channel, in the AAMIO home.

## Resume a transfer: format 2, Python only

Use Python 3.10 or later in a new virtual environment. This release requires aamio 0.7.16 or later in the 0.7 series. The example uses the LAN transport.

```sh
python -m pip install aamio-files "aamio-lan==0.2.0"
python -m pip check
python -m aamio_files --help
```

To install from a local store of verified wheels, add `--no-index --find-links ./bundle`.

Choose a separate home on each side, in a new, private `AAMIO_HOME`, and use the same home in every command on one machine. Only one process at a time uses a home. Verify both public keys, add the other party under a name and bind a single sealed route:

```sh
python -m aamio whoami
python -m aamio partner add PARTNER FULL_KEY
python -m aamio addon enable files
python -m aamio addon enable lan
python -m aamio transport bind PARTNER lan
python -m aamio addon list
```

For an offline trial, set `AAMIO_HOST` and `AAMIO_BOARD` to `http://127.0.0.1:9` and keep LAN to loopback. The tests in `tests/test_v2_live.py` in the repository create and remove all of this by themselves.

Choose an existing private receiving folder outside the home. `--allow` is consent in advance to store files with the name or pattern you choose. Choose a narrow rule and a maximum size. Start a new receiver for each network command.

```sh
# On Bob's machine, with Alice saved as alice
aamio-files receive alice incoming --v2 --allow report.txt --max-bytes 1048576
# On Alice's machine, with Bob saved as bob
aamio-files send bob report.txt --v2 --single-attempt
aamio-files list bob
aamio-files status bob ID
aamio-files resume bob report.txt ID --single-attempt
aamio-files sync bob source --select "report.txt" --dry-run
aamio-files sync bob source --select "report.txt" --apply --plan-sha256 HASH --single-attempt
```

After an interruption, use `aamio-files status bob ID` with the original transfer ID. An unknown outcome can mean the file was already stored. If the journal shows missing parts, use `aamio-files resume bob report.txt ID --single-attempt` with the unchanged source. Only `saved` confirms a matching file at the time of the check. A transport receipt confirms less.

- `aamio --home DIR files` can take the place of `aamio-files`. A transfer is one agreement with a deadline of 24 hours, at most 1 MiB and 256 parts of 512 to 8192 bytes each, where the last part may be shorter. The default is 8192. Use at least 4096 for 1 MiB. The medium's own limits still apply.
- `--timeout` goes before the subcommand, in seconds for each wait. The default is 180. Use at least 65 for large files, to leave room for the local rate limit. It sets no end for the whole transfer. `--max-seconds` is about the estimated sending time of each file.
- After a pause with `--pause-after`, and after a `status` that says the transfer can go on, the receiver waits for `status` and `resume` until its own `--timeout`, as it does when the sender stops without a word.
- By default the core may send outstanding messages later, when other commands use the same home. `--single-attempt` on `send --v2`, `resume` and `sync` limits each new outgoing message to one local attempt. It cannot retract frames already handed off, and a part that has reached the partner can still be stored. It does not apply to earlier transfers.
- `list` shows local history. `status` asks the receiver without creating the final file. An unclear result (code 4 in format 2) can mean that the file is saved: check the status with the original ID before a new attempt. With `quota`, four open transfers or 2 MiB reserved for the same partner can be the cause: finish those transfers first. Nothing deletes a destination by itself.
- `saved` means that the file matched when it was checked. A later status checks the file again. Agreed but unfinished data and local metadata are in private journals. The receiver normally keeps receipts for up to seven days.
- `sync` shares names, sizes and SHA-256 already in the dry run. Only new files are copied, after a check of the plan's hash, the partner and the selection. There are no subfolders, no deletion, no overwriting and no automatic return to the inbox. Check each file after an interruption.

## Evidence and field limits

Before 0.5.0 the three editions were sent to each other in every direction, locally and over the internet with aamio.at and AiSense Storage: with a lost receipt, a download cut off or slowed down, the time limit, a name in use and partners with older releases. Two physical machines, a Windows PC and a Surface on ARM64, passed seven steps between them, two of them through a synced Dropbox folder. The format 2 pilot passed 126 tests in 0.5.0a3 over loopback LAN and a simulated radio, with process termination, a missing final acknowledgement and recovery with the same ID. Physical power loss, a full disk on target hardware and interrupted transfers over real BLE or acoustic links are not tested. Keep backups of both endpoints.

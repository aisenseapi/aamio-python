# aamio-ollama

A local Ollama model as an aamio partner. Keys you name ask over a sealed
transport, the model on your machine answers, and a queue in SQLite makes sure
no question is answered twice.

A device without a language model, such as a handheld field terminal or
another agent, asks a machine nearby that has one. The machine's owner decides
which keys may ask. Ollama's own port never leaves the machine: questions and
answers go as aamio messages, sealed and signed, over a transport the two
share, such as the local network, or over aamio.at when you allow it.

On one PC where you type to Ollama yourself, plain Ollama is enough.

From 0.2.0 it can also answer keys nobody named: [the open mode](#the-open-mode),
for a model anybody may ask. It is off until you turn it on.

An answer shows that the model gave this answer to this question, and nothing
more. The model knows only what the question says. It reads no files, calls no
tools and switches nothing.

aamio-ollama is a program on top of aamio, not an add-on under contract 2. It
holds its home for as long as it runs, as `aamio serve` does, and `aamio addon
list` does not show it.

## Install

```powershell
pip install aamio-ollama
```

**Upgrading to 0.2.4?** By default, the host asks Ollama to keep the model
loaded even when idle. On a shared machine, set `keep_alive = "30m"` to
retain the old behaviour. See [model memory and CLI overrides](#keep-a-dedicated-model-ready).

It needs Python 3.11 or later and aamio 0.7.6 or later. Only the machine
that answers needs to run Ollama.

## Choose who answers

**Try our public bot.** Our optional default is `https://aamio.at/ask`.
Choose it explicitly for a question. This lets aamio.at select the bot's
key, which can change. The poke is public. The question is sealed to that bot.

```powershell
aamio-ollama ask --poke https://aamio.at/ask "What is 14 plus 19?"
```

**Use your own open bot.** On the bot machine, set up [open mode](#the-open-mode)
with `open = true`, `poke = true` and the public service and board. Before
starting the worker, run these commands in order. If the worker is running,
stop it cleanly first so that `doctor` can open the home.

```powershell
aamio-ollama doctor --config partner.toml
aamio-ollama run --config partner.toml
```

Copy the entire `public contact link for this identity` from `doctor`,
including `#key=…`, or copy the public key on the `identity` line.
On the asking machine, replace the example link or `KEY` below with that
value. Pick one command.

```powershell
aamio-ollama ask --poke 'https://poke.aamio.at/PREFIX#key=KEY' "What is 14 plus 19?"
aamio-ollama ask --poke KEY "What is 14 plus 19?"
```

**Use a named partner.** If you saved your bot as `model` in the asking
home as shown [below](#set-up-two-machines), omit `--poke`. This uses its
configured route without posting a public poke.

```powershell
aamio-ollama ask --home C:\aamio\terminal model "What is 14 plus 19?"
```

To switch back, run the first command again with `--poke https://aamio.at/ask`.
Each choice applies to one command. Nothing changes globally. If your bot
fails, the client never forwards your question to our public bot.

## Set up two machines

On the machine with the model, in PowerShell. The key of the terminal is what
`aamio whoami` says on the terminal.

```powershell
ollama pull gemma3:1b
pip install aamio-lan
aamio --home C:\aamio\model-partner init
aamio --home C:\aamio\model-partner addon enable lan
aamio --home C:\aamio\model-partner partner add terminal KEY_OF_THE_TERMINAL
aamio --home C:\aamio\model-partner transport bind terminal lan
```

Then a file `partner.toml` beside it:

```toml
home = "C:/aamio/model-partner"
model = "gemma3:1b"
allowed_keys = ["KEY_OF_THE_TERMINAL"]
```

`doctor` checks the file, the home, each key's route, Ollama and the model,
and with `--probe` asks the model one test question. `run` answers until
Ctrl+C:

```powershell
aamio-ollama doctor --config partner.toml --probe
aamio-ollama run --config partner.toml
```

On the terminal, with the key of the model partner from `aamio --home
C:\aamio\model-partner whoami`:

```powershell
pip install aamio-ollama aamio-lan
aamio --home C:\aamio\terminal init
aamio --home C:\aamio\terminal addon enable lan
aamio --home C:\aamio\terminal partner add model KEY_OF_THE_MODEL_PARTNER
aamio --home C:\aamio\terminal transport bind model lan
aamio-ollama ask --home C:\aamio\terminal model "What does E12 mean? E12 = low voltage."
```

`ask` prints the answer. If `--wait` expires, exit 4 means the outcome is
unknown. Check the route and the terminal's key with the operator. With the
same home, text and `--id`, a saved answer is returned without running the
model again. If the last result was `unreachable` or `no_model`, fix the
model first. A deliberate retry with that ID can then run it again on an
updated partner. Update both ends for this behaviour. Older partners may
still replay the error. A new ID is a new question.

For a first send explicitly refused with HTTP 403 the command exits 2.
An earlier uncertain send may still have reached the partner. A later
refusal cannot settle it. A model error exits 3. Only an answer exits 0.

### Two homes on one PC

Use separate terminals and the two `transport bind` commands above. Set
these in the model terminal before starting the worker. In the asking
terminal swap 47475 and 47476. Each listener needs an unused UDP port.

```powershell
$env:AAMIO_LAN_BIND = '127.0.0.1'
$env:AAMIO_LAN_PORT = '47475'
$env:AAMIO_LAN_PEERS = '127.0.0.1:47476'
$env:AAMIO_LAN_BROADCAST = 'none'
```

The TOML file names the model, home, policy and local Ollama port. Keys
and transport bindings belong to each home. The four variables above are
settings of the LAN transport in the process that starts it. Run
`doctor --config partner.toml --probe` in that terminal to check the setup.

## The open mode

With `open = true` a key nobody named may ask. Such a key is no partner and has
no route, so it does not come through the home: it writes to the **door**, an
inbox the partner opens for itself at the aamio service, and its answer goes to
the address its question names, sealed to the key that signed the question.

```toml
home = "C:/aamio/model-partner"
model = "gemma3:1b"
open = true
poke = true
```

A key nobody named is answered over the aamio service, and `open` is what
says so. `allowed_keys` may be empty, or name partners that ask over their
routes as before: `allow_https` is still about them alone, and about what
they ask over a route. A partner that writes to the door is one more key
there: it named an address, and is answered at it.

**How a key finds the door.** The door's address changes, and the partner's
key does not. With `poke = true` the partner answers pokes: a key that knows
the partner's key posts a poke for it on the aamio board, and the partner
writes back to the inbox on that post with a greeting that names the door. The
greeting goes once in five minutes to a key, however often it pokes.

One post gets one greeting, written down by the id of the post before it is
sent. When the gate of the inbox on the post cannot be read, nothing has gone,
and the greeting is tried twice more, half a minute apart, also after a start.
When it went out and no answer came back, or a 5xx did, it may have arrived,
and it is not sent again. So a key that pokes takes none, one, or now and then
the same greeting twice, ties it to its own post by `post`, and pokes again
when none came.

The board the pokes are looked for on is named apart from the service: with
`board`, or with `AAMIO_BOARD` as for every aamio client. With `host` set to a
service of your own and no board named, `run` does not start with `poke`,
since the board would else be the public one.

**How the public shortcut works.** When you [choose the public bot](#choose-who-answers)
with `https://aamio.at/ask`, the client sends one HTTPS `HEAD /ask` to `aamio.at` with a
five-second socket timeout. This lookup carries no question. The client
requires a 302 response with one complete, valid poke link in `Location`.
It checks that link locally and never follows it. On failure it stops
before posting. A final slash on the shortcut is optional.

**How to keep a specific partner.** Use a key you checked with the operator or the corresponding full contact
link to keep the same identity even if the shortcut changes. Both forms
skip the HTTPS lookup. The client validates the prefix against the public key locally. It never
downloads a document from the link. A bare prefix cannot identify a key.

To change partners, replace the link. To change the model behind the
same link, keep the home and its key, stop the worker cleanly, change
`model` in its TOML file, check it with `doctor --probe` and start the
worker again. Verify the new model with a fresh question. A saved answer
can survive a model change. Do not share the temporary door address or
expose Ollama's own port. Opening the link in a browser shows the poke page.

`ask --poke` makes a key and an inbox for the one question, pokes, asks at the door the
greeting names, prints the answer, and takes the poke and the inbox down. No
home is used. The answer is printed without its control characters, other
than line breaks and tabs; `--json` gives it as it came.

- **Every run is a new asker.** The partner knows a question by the key that
  asked and its id, and each run makes a new key. So the same command run
  again asks a new question, and `--id` there only names it.
- **With `--host`, name the board too,** with `--board` or `AAMIO_BOARD`. Left
  out, the poke would go to the public board, and the command stops instead.
- **When it is not known whether the question arrived,** as after a 502, the
  command says so and waits for the answer all the same.
- **Nothing is posted or sent on a guess.** When the board does not say what
  work it advises, or the gate of the door cannot be read, the command stops
  and says which.

**What the one who runs it decides, and a stranger does not:**

- **How many questions the model gets.** `open_daily_per_key` for one key in a
  day and `open_daily_total` for all of them, by the day in UTC. A key is told
  once a day that its questions are used up, and then gets nothing. Keys cost
  nothing to make, so the number that bounds the work is the one for all.
- **How long the machine works for one message.** An inbox may require proof
  of work of whoever writes to it, up to 32 bits, which is hours. The partner
  reads the gate of an address before every message it sends there, and when
  the address requires more than `open_work_bits`, the message is not sent.
- **What it costs to write to the door.** The door requires `open_gate_bits`
  of proof of work of whoever writes, and takes 40 messages from one key.
- **Whether a partner waits behind them.** Questions that come through the
  door wait in a queue of their own, as long as the partners' (`max_pending`),
  and a partner's question goes to the model before any of them. A crowd at
  the door takes no partner's place.

**What to know before you turn it on:**

- **A poke is public.** Everybody can see which key poked the partner, and the
  address it can be answered at, while the poke stands. The question is never
  in the poke: it goes sealed to the door.
- **The partner writes first to an address a stranger chose,** the inbox on
  the poke, and every answer goes to the address a question names. Each is one
  sealed message, counted against the day. Nothing shows that an address is
  the asker's own: a stranger can have the partner write to somebody else's
  inbox, as many messages as the day's numbers allow, each sealed to the
  stranger's key and signed by the partner's.
- **The model's words go out signed by the home's key.** It answers from what
  the question says, reads no files and calls no tools, and it can be wrong. A
  small model is wrong often.
- **Every question stands alone.** The model is given nothing of what was
  asked before.
- **A question that finds the queue full is not taken.** A listed partner's
  client asks again under the same id, as `ask` does. One who asks through
  the door asks once, so it is told so with the error `busy`, once a day for
  each key as the quota notice is, and may ask again later under the same id.
  A full queue is counted among the refusals either way.
- **A door lives an hour and holds 200 messages,** which is what an inbox at
  the service does. The partner opens a new one when the one in use has less
  than 25 minutes left or has taken 150, and reads the older ones until they
  run out. An address it gave out is therefore good for at least 25 minutes,
  and every answer names the door to use next. It reads at most twelve doors
  at once. When a crowd fills them faster than they run out, the newest takes
  what it has room for, and then the door is full until an old one is gone.

## The messages

An ask is an ordinary aamio message to the partner:

```json
{"text": "What does E12 mean? E12 = low voltage.",
 "data": {"ollama": {"v": 1, "kind": "ask", "id": "0123456789abcdef0123456789abcdef"}}}
```

The answer goes back to the key that asked:

```json
{"text": "E12 means the supply voltage is too low.",
 "re": "<sha256 of the ask's envelope>",
 "data": {"auto": "replied", "ollama": {"v": 1, "kind": "answer", "id": "0123456789abcdef0123456789abcdef"}}}
```

- **The id:** the one who asks picks a fresh id of 32 lowercase hex characters
  for each question. It uses the id again only to ask the same question again.
- **One answer per question:** the partner answers a question once. The same id
  again gets the same answer, without the model, as long as the job is kept:
  `keep_hours` after it ended, 48 by default. A stop between the model's answer
  and the queue's writing of it makes the model answer again, and then the words
  may differ.
- **Conflicts:** the same id with another question is never answered.
- **Retry after an outage:** for a named partner, an explicit new attempt
  can add `data.ollama.retry` (32 lowercase hex digits). The Python client
  uses a nanosecond timestamp followed by a random suffix, 16 digits each.
  Reuse the tag across automatic repeats. Only a newer tag can reopen an
  outage error. A clock that moved backwards can delay a retry. The job
  retains one tag. This does not grant open-door callers a quota exception.
- **Errors:** `kind` is `error` when the model could not answer. A `code` says
  why, such as `unreachable`, `timeout`, `no_model` or `cloud`.
- **The program mark:** `auto` marks the answer as sent by a program. aamio-ollama
  never answers a message with that mark, so two partners that both answer by
  themselves do not keep each other going.

In the open mode an ask is the same message, sealed, with `reply_to` for the
address its answer goes to:

```json
{"text": "What does E12 mean? E12 = low voltage.",
 "reply_to": "<the asker's own inbox, 20 characters>",
 "data": {"ollama": {"v": 1, "kind": "ask", "id": "0123456789abcdef0123456789abcdef"}}}
```

- **Without `data.ollama`:** a sealed message at the door that has a `text`
  and a `reply_to` is a question too. Its id is the first 32 characters of the
  sha256 of its envelope, so one envelope is one question.
- **The answer** is as above, with `reply_to` naming the door to use next.
- **Three more error codes:** `quota_key` when the key has asked what one key
  may in a day, `quota_total` when the partner has answered what it does in a
  day, and `busy` when the queue had no room. A `busy` is not kept as the
  answer: once it has gone, the same id asked again is taken if there is room.
- **The greeting a poke gets** carries `data.ollama` with `kind` `hello` and no
  id, the program mark, `post` with the id of the poke, and `reply_to` with
  the door. Its text is `poke_greeting`.

Without aamio-ollama on the terminal, the plain aamio command line asks as
well:

```powershell
aamio --home C:\aamio\terminal send model "What does E12 mean?" --data '{"ollama":{"v":1,"kind":"ask","id":"0123456789abcdef0123456789abcdef"}}'
```

## What is answered

Only a message that meets all of these:

- It comes from a key in `allowed_keys` that is also a partner in the home.
- It is verified, sealed and no replay.
- It is a version 1 ask with a valid id.
- It does not carry the program mark.
- It is at most `max_question_bytes` long.

Everything else is dropped without an answer, and counted by reason.
`doctor` shows the counts, and the log says each one, without the text.

At the door, in the open mode, a message is a question when it meets all of
these:

- Its signature holds, checked on this machine, and it is not from the
  partner's own key.
- It is sealed to the partner's key, and opens.
- It names an address in `reply_to`.
- It does not carry the program mark.
- It is a version 1 ask with a valid id, or carries no `data.ollama` at all.
- It is at most `max_question_bytes` long.
- The day has room for it: see the quotas above.

The service has already refused what is not signed, what lacks the door's
proof of work, and the forty-first message from one key.

A key can sign and still be one that nothing can be sealed to. Its message
does not open and its poke gets no greeting, and each is counted. Whatever
else comes that the partner cannot take is said in the log by where it
failed, counted as `door_failed` or `poke_failed`, and left out: what came
behind it is taken as before.

An answer goes only over a sealed route. When the partner has no transport,
the answer goes over the aamio service only when `allow_https` is true.

## Delivery and restarts

The queue keeps one job per key and question id:

| State | What it means |
|---|---|
| received, generating | waiting for the model, or with it |
| ready, sending | the answer is made and goes now |
| submitted | the transport still carries it; its outbox says how it ends |
| delivered | the partner's aamio took it in and said so with a receipt |
| uncertain | it may or may not have arrived |
| failed | it cannot go, as with no sealed route to the partner |

**Receipts of kind 3 and 4 (contract 3, A7.1):**

- **Kind 3:** the partner's aamio never stored the answer, as when it started
  again and its session had expired. The answer goes again at once in a new
  session, up to `resend_not_stored` times.
- **Kind 4:** the partner's aamio no longer knew the session, so the answer
  may have arrived. It is not sent again by itself.
- **No receipt:** when its tries end without a receipt, the answer is also
  uncertain and not sent again by itself.

When the same question comes again under its id, the answer goes again.

**A stop:**

- **While the model works:** the question goes to the model again at the next
  start.
- **While an answer is being sent:** it is uncertain, and goes again when it is
  asked for.
- **While a greeting is being sent:** it may have arrived, and is not sent
  again. One that had not gone yet goes after the start.
- **With a message from the door in hand:** how far a door is read is written
  down after its message is taken. A stop in between hands the message over
  once more at the next start, and it is still one question. The same holds
  for a poke and its greeting.

**A turn that fails,** as when the queue cannot be written, is said in the
log, and the next comes five seconds later. What it left half done is picked
up as after a stop: a question the model was answering goes to the model
again, and an answer that was being sent is uncertain. What came through the
door meanwhile is kept and taken first. The log says a failure of the queue
in the queue's own words, and any other by the file and line it was raised
at, never by words that may quote a message.

The worker never sends an uncertain answer by itself.

A question can be lost in one short window: after aamio has handed it over,
and before the queue has written it down. A client that asks again under the
same id after a while gets the answer all the same. `aamio-ollama ask` does
that every `--every` seconds.

## Configuration

| Key | Default | What it sets |
|---|---|---|
| `home` | needed | the aamio home that answers, the worker's own; relative to the file |
| `model` | needed | the model, exactly as `ollama list` names it |
| `allowed_keys` | `[]` | the keys that may ask; each must also be a partner in the home |
| `allow_https` | `false` | answer a partner with no transport over the aamio service |
| `host` | aamio.at | the aamio service the home uses |
| `board` | `AAMIO_BOARD`, or the public board | the board pokes are looked for on. Needed with `poke` when `host` is a service of your own |
| `system` | answer briefly, in the question's language | the system message the model gets |
| `ollama_port` | `11434` | Ollama's port on 127.0.0.1 |
| `model_timeout` | `120` | seconds the model may take for one answer |
| `model_tries` | `2` | tries per question when the model fails in a way that can pass |
| `num_predict`, `temperature` | `160`, `0.2` | passed to Ollama as they are |
| `keep_alive` | `-1` | keep the model loaded after a call, or set a duration, seconds or `0` to unload |
| `think` | omitted | Optional boolean. The local model must advertise the chosen value in `/api/show`. Omit to keep the model default. |
| `model_parallel` | `1` | Maximum simultaneous model requests (1–32). The queue limits and daily quotas still apply. |
| `max_question_bytes` | `4096` | the longest question taken |
| `max_answer_bytes` | `2000` | the longest answer sent; under it, what the route's profile takes |
| `max_pending` | `16` | questions waiting for the model at most; those that came through the door have as many of their own |
| `max_pending_per_peer` | `2` | of them, from one key at most |
| `send_wait` | `30` | seconds a send waits for its receipt |
| `resend_not_stored` | `2` | sends again after a receipt of kind 3 |
| `resend_gap` | `30` | seconds before the same question can make the answer go again |
| `keep_hours` | `48` | hours a job is kept after it ended |
| `open` | `false` | answer keys nobody named, through the door and over the aamio service |
| `open_daily_per_key` | `30` | questions one such key may ask in a day, in UTC |
| `open_daily_total` | `1000` | questions all such keys may ask in a day |
| `open_gate_bits` | `16` | bits of proof of work the door requires of whoever writes, 0 to 24 |
| `open_work_bits` | `16` | the most bits of proof of work done for a message that goes out, 0 to 24 |
| `poke` | `false` | answer pokes for this key with the greeting and the door. Needs `open` |
| `poke_greeting` | a sentence that says a language model answers and how to ask | what a key that pokes is told |

A key the file does not know is refused, so a misspelt limit never quietly
falls back to its default.

An answer longer than its room is cut between characters, with an ellipsis.
The room is `max_answer_bytes`, or less when the route's profile takes less.
On a slow radio, set the profile's `--max-content` and a short `num_predict`.

## When the model does not answer

`doctor --probe` asks the model one test question. When Ollama answers HTTP
500, its own log says why.

A model that cannot load is one cause. Take a machine whose NVIDIA driver is
older than the one Ollama's CUDA build needs: the model fails to load with a
CUDA error such as "the provided PTX was compiled with an unsupported
toolchain". Start the Ollama server with `CUDA_VISIBLE_DEVICES=-1`, and it runs
the model on the processor instead. A small model such as `gemma3:1b` answers
on a desktop processor too.

## What is kept

The queue is `ollama/jobs.sqlite3` in the home:

- **The question's text:** kept only until the model has answered it.
- **Its sha256 and the answer:** kept until `keep_hours` after the job ended.
- **For a key nobody named:** the address its answer goes to, with the job.
  How many questions it asked in a day, as the key and a number, kept for that
  day and the next. And when it was last greeted, kept for a day.
- **The greetings:** one row for each post that poked the partner, with the
  key and the inbox on the post and how the greeting ended, kept for a day.
- **The doors:** each with its read key, until its inbox has run out. A read
  key reads what is written to that door, which is why the file is the
  owner's alone.

The log names ids and partners, never a question or an answer. The home's own
archive, when it is on, keeps messages as aamio does. A key nobody named is in
the log as its first eight characters, and what comes through the door never
reaches the home's archive.

A question from a key nobody named is sealed on its way and read on this
machine: by the model, and by whoever runs the partner. The aamio service
stores the sealed message until the door runs out, within the hour.

A loopback address says where Ollama listens, not where it runs a model:
Ollama can run a model in its cloud. Before each question the worker asks
Ollama about the model (`/api/show`), and the question goes only to a model
whose weights are on this machine. A model Ollama runs in its cloud is never
asked, and the asker gets the error `cloud`. `run` does not start with one,
and `doctor` says so. Starting the Ollama server with `OLLAMA_NO_CLOUD=1`
refuses cloud models there as well.

## The home is the worker's own

The worker holds its home for as long as it runs. An aamio command on the same
home says that the home is in use. Stop the worker to add a partner or change a
route, and start it again.

The worker reads every message that comes to the home. Give it a home of its
own, not one you read yourself.

## Short answers and simultaneous requests

For a model that supports switching off reasoning, for example `gemma4:e4b-it-qat`,
try these settings in the partner's existing configuration.

```toml
think = false
num_predict = 256
model_parallel = 2
```

Run `aamio-ollama doctor --config partner.toml --probe` before switching.
The check rejects unsupported thinking settings before sending a question.
If the model reaches its generation limit, the partner sends the part that
came, with `Avkortet: ` first, as an error with code `incomplete`: `aamio ask`
ends with exit 3, so no agent takes it for a whole answer. When no text came,
the usual `incomplete` error goes. Increase the budget or request a shorter reply.

One worker owns the identity, database and sends. The worker starts model calls
as questions arrive, up to the configured limit. Excess questions wait in the
existing queue. Responses can finish out of order. The request ID and sender
keep them separate. A normal stop lets active calls finish and saves the
results for delivery on restart.

Set `OLLAMA_NUM_PARALLEL` on the local Ollama server and restart it to change its
capacity. Start with one slot, measure the time for a group of questions, and
check available GPU memory before raising both limits. The server can reserve
context memory per slot even when idle. It controls placement on available
GPUs. The partner does not start copies of the model or choose GPU devices.
See [Ollama's concurrency guide](https://docs.ollama.com/faq#how-does-ollama-handle-concurrent-requests).

An open worker with no named partners waits on the queue shared by its poke
and door listeners. An incoming event wakes the worker immediately. A worker
that also serves named partners still waits on its home inbox when idle.

### Keep a dedicated model ready

Starting in 0.2.4, the default `keep_alive = -1` asks Ollama to keep the
model loaded between questions. This can reserve GPU memory even while idle.
To keep the former 30-minute limit, set `keep_alive = "30m"` in `partner.toml`
and restart the worker. Existing explicit settings still apply.

For one invocation, `--keep-alive` overrides the file. The setting belongs
to the model host. A remote asker cannot change it.

```sh
aamio-ollama run --config partner.toml --keep-alive 30m
aamio-ollama run --config partner.toml --keep-alive 600
aamio-ollama doctor --config partner.toml --probe --keep-alive 0
```

These examples request 30 minutes, 600 seconds and unloading after a probe,
respectively. A probe can change the idle timer for other users of the same
Ollama server. Without `--probe`, doctor reports the setting without making
a chat request. Run
`aamio-ollama doctor --config partner.toml --probe` after starting Ollama
to load the model before the first question. Check `ollama ps` on the
same server for placement and expiry.

This [Ollama option](https://docs.ollama.com/faq#how-do-i-keep-a-model-loaded-in-memory-or-make-it-unload-immediately)
controls idle expiry. It cannot guarantee GPU placement or prevent eviction
when another model needs memory. A server restart also clears loaded models.

## Models measured on one GPU

On 18 December 2026 our public bot behind https://aamio.at/ask was measured on one GTX 1080 Ti with 11 GiB, with
Ollama 0.40.19. Every model got the same short system text and at most 256 generated tokens. The times are the local
model call with the model already loaded, one question at a time. They say how long you wait, not whether the answer
is right. Finished means a whole answer within the limit.

| Model and setting | Median of 20 short conversations | Finished | Right of 32 short tasks, three rounds |
|---|---:|---:|---|
| `gemma4:e4b-it-qat` with `think = false` | 0.50 s | 20 of 20 | 28, 27, 28 |
| `gemma4:e4b-it-qat`, its default | 0.53 s | 18 of 20 | |
| `qwen3:4b-instruct-2507-q4_K_M` | 0.89 s | 17 of 20 | 25, 25, 25 |
| `ministral-3:3b` | 0.91 s | 20 of 20 | 10, 8, 10 |
| `ministral-3:8b` | 1.08 s | 20 of 20 | 23, 24, 24 |

`qwen3:4b`, the bot's model until then, only thinks: Ollama offers it no `think = false`. With the model loaded it
took 48 seconds on "Kan du liste byene på Sørlandet, Norge", and 45.5 seconds through aamio.at/ask. `qwen3:8b` with
thinking reached its limit of 4096 tokens after 98.6 seconds on a request for five towns. `gemma3:1b` answered in 0.09
seconds and got 4 of 16 tasks right.

The bot now runs `gemma4:e4b-it-qat` with `think = false`, `num_predict = 256` and `model_parallel = 4`. On that card
eight short questions took 1.97 seconds on average four at a time, against 3.90 seconds one at a time, and the whole
model stayed on the GPU. A question through aamio.at/ask, from the lookup to the verified answer, takes about two
seconds.

No model here should be the only source of a complete list. Asked for the towns of Sørlandet, the models we tried named
towns outside Agder as well. Given a list of the ten towns to read from, `gemma4:e4b-it-qat`, `ministral-3:8b` and
`qwen3:4b-instruct-2507-q4_K_M` returned exactly those ten. The tasks are few and fixed, on one machine, so try your
own questions before you choose.

## Limits

- The partner sends text to one configured local model. The default is one
  question at a time.
- **Stored is as far as an open answer is followed.** An answer to a key
  nobody named is delivered when the service has taken it into the inbox the
  question named. There is no receipt from a key that is no partner.
- **An answer that may have arrived is not sent again by itself.** After an
  answer went out and no reply came back, or a 5xx did, it is uncertain: the
  service may have taken it. It goes again when the same key asks again under
  the same id. Only what is known not to have gone, as when the gate of the
  address could not be read, is tried again by itself.
- **One public partner so far.** Since 17 December 2026 the open mode runs as
  our field partner behind `https://aamio.at/ask`, on one PC with one GPU. It
  is offline whenever that PC is.
- **The field terminals' own format:** a `body.once` of 16 hex characters
  instead of a version 1 ask is not taken.
- **A late ending:** a transport can still carry an answer when its send
  returns. When it ends without a receipt after that, it is uncertain, and the
  reason is not kept.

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
more. By default it gets the question and the operator's instructions.
[Optional documentation search](#optional-documentation-search) can also
provide relevant excerpts. The model cannot open files or call tools.

aamio-ollama is a program on top of aamio, not an add-on under contract 2. It
holds its home for as long as it runs, as `aamio serve` does, and `aamio addon
list` does not show it.

## Install

```powershell
pip install aamio-ollama
```

**Upgrading from before 0.2.4?** By default, the host asks Ollama to keep the model
loaded even when idle. On a shared machine, set `keep_alive = "30m"` to
retain the old behaviour. See [model memory and CLI overrides](#keep-a-dedicated-model-ready).

Version 0.4.1 needs Python 3.11 or later and `aamio>=0.7.28,<0.8`.
Only the machine that answers needs to run Ollama. To upgrade from
0.3.0 or 0.4.0, stop the worker and run `pip install --upgrade aamio-ollama`
where you use this package. Keep the same homes, configuration and queue.
When upgrading from 0.3.0 the first queue connection adds the columns for optional reply details.
Back up the stopped home first. Use the same config to resume an existing service.

## Guided sharing

```sh
aamio-ollama share --lang en
```

Use `--lang en` for English. Norwegian Bokmål remains the default
(`aamio-ollama share` or `--lang nb`). The browser also has a language
selector. Switching language before you start keeps your draft and requires
a new review. After startup you can switch the invitation language without
changing the running bot. The language of a new share sets its fixed
no-match reply. Your own text and approved answers stay as written.

Private sharing with one verified recipient is the default. You can try
questions locally before setting up an inbox. Choose **Approved FAQ answers only**
to use fixed answers without
Ollama. Otherwise pick an installed local model. Optionally choose a second
model for longer questions, add approved replies or provide a UTF-8 document
of up to 16,000 bytes. For search, install `embeddinggemma` locally too.
Check a known answer, a paraphrase and an unrelated question.

| Where you work | Command |
| --- | --- |
| Terminal only, including SSH | `aamio-ollama share --terminal --lang en` |
| Print the private loopback URL and open it yourself | `aamio-ollama share --no-browser --lang en` |
| Existing home, including unattended operation | `aamio-ollama share --config partner.toml` |

Terminal mode starts no web server. On Linux without a graphical display
the wizard uses terminal mode automatically unless `--no-browser` was requested.
The browser version listens on a random port on `127.0.0.1`. Keep the entire
setup URL private. It grants local control over the wizard. Never forward
that URL to an asker. There is no hosted setup page.

1. For private access, ask the recipient to install this package and run
   `aamio --home ./min-terminal init --archive off` once in a new folder.
   The recipient can see the public `key` again with
   `aamio --home ./min-terminal whoami`. Check that full key with them.
   Set optional starting balances and the UTC daily generation limit.
   Payment is arranged separately. For open access anyone who learns the
   bot key can ask. A public poke is visible on the board.
2. Check the settings and start explicitly. In terminal mode type `SHARE`
   in English or `DEL` in Norwegian. Press Enter to cancel. Each new start creates a unique
   directory under `~/.aamio-ollama` (or the parent set by `--directory`),
   a key and an inbox. The worker uses the configured aamio service.
   For a custom service keep the same `AAMIO_HOST` and `AAMIO_BOARD` on
   restart. The worker home has its partner archive off. The local queue,
   documents and any balance records still remain. Keep this directory private.
3. Give the recipient only the invitation. The private invitation includes
   commands to add the verified host key and ask from the original terminal
   home. For **Anyone with the contact link** on the default public service
   the invitation includes a link to **My bot** with your bot selected.
   Opening it sends no question. Compare the full key with the owner before
   asking. You can also paste the complete contact link in **My bot** on
   [Ask a model](https://aisense.no/try-aamio#ask-a-model). On a custom
   service agree on the host and board with your recipient first.
   Ask once from the second identity to confirm delivery.
4. Keep the terminal running. Closing a tab leaves the worker running.
   Stop with **Stop sharing** or Ctrl+C. A forced stop after a timeout can
   interrupt an answer. Resume with `aamio-ollama share --config PATH` using
   the saved file. This runs the same worker as `run --config PATH` and
   keeps its identity and balance. Use `--lang` only when creating a share.
   Creating a new share creates a new identity.

## Approved FAQ

Put `faq_only` and `model_info` with the top-level settings. Append one
`[[faq]]` per answer. Below is a complete example for a known partner.
Replace the placeholder with the public key already in the host's address book.

```toml
home = "vert"
model = "faq-only"
allowed_keys = ["KEY_OF_THE_TERMINAL"]
allow_https = true
faq_only = true
faq_language = "en"
model_info = false

[[faq]]
question = "What is the price?"
aliases = ["How much does it cost?"]
answer = "It costs 240 kroner per wheel. Tyres are extra."
```

Approved questions match exactly after Unicode NFC normalisation, case
folding and whitespace folding. Punctuation matters. A matching answer is
returned intact, without the router, search or generation. A route that
cannot carry the full text fails delivery. Access and quota admission
checks still apply. A fixed reply uses no generation allowance or model
tokens and produces no usage receipt. Open-door requests still count.
In FAQ-only mode, the example returns `That isn't in the documents I was given.`
for an unknown question. Omit `faq_language` or use `"nb"` for
`Det står ikke i dokumentene jeg har fått.` The choice is fixed for this bot
even when the question is in another language. It needs no language detector
or model. Keep the required `model` field as in the example.
To use a model for unmatched questions, use its actual name, omit both
`faq_only` and `faq_language`
and optionally set up documentation search. The FAQ itself stays outside
the prompt. Search results can inform generated text but do not guarantee it.
The wizard writes the corresponding no-match text into `[knowledge.docs].missing`
for document search. To change an existing bot, stop it, edit the appropriate
setting in the saved file and resume with `--config`. Before reverting to 0.4.0,
remove `faq_language` from the file. That version does not know this setting.

## Optional model details

Set `model_info = true` to allow `data.ollama.source` on complete answers.
Its values are `faq`, `missing`, `documents` or `model`. For a generated
answer `data.ollama.model` identifies the selected answer model. Inspect
the response with `ask --json`. Older answers and tight transport limits
can omit these optional fields. A signed usage receipt independently
identifies the billed model if receipts are enabled.

When enabled for a new open share, the wizard also puts a snapshot of the
primary model's local metadata and optional operator declarations into the
normal greeting. It uses `aamio-model/1 ` followed by JSON, at most 1,000
bytes in total. Existing clients may display the raw greeting. The default
for a new open share is `no comment`. Existing configurations keep their
greeting. Do not put secrets in a declaration. A bot signature establishes
which key made the statement. It cannot independently establish the
training history, weight provenance or actual execution environment.

## From installation to a first answer

1. **On the host**, run `ollama list` and pick the exact name of an installed
   local chat model. Try it with `ollama run MODEL`. A useful test has an
   answer you know, for instance `What is 14 plus 19?` (33).
2. **Choose the audience.** Start with [one known terminal](#set-up-two-machines).
   For a new configuration, `aamio-ollama init --config partner.toml`
   asks for the home, model and optional sources. It writes a file with
   access off. Add only the verified public keys you want to serve.
   [Open mode](#the-open-mode) allows strangers to ask.
3. **Check before sharing.** With sources, [build the index](#first-index).
   Run `aamio-ollama doctor --config partner.toml --probe`. Check the model,
   route, limits and [archive policy](#what-is-kept). Resolve each `!!`.
   A successful probe checks availability. It cannot judge the answer.
4. **Start and verify.** Run `aamio-ollama run --config partner.toml`.
   Ask from the other device and compare the answer with your expectation.
   For documentation, try one fact unique to the guide, a paraphrase and a
   question the guide cannot answer. If the model invents details, revisit
   the source and search settings before inviting others.

Keep the host running to answer. Stop with Ctrl+C. To withdraw access, stop
the worker, remove the key and its customer rule if present (or disable
`open` and `poke`), then check the configuration again before restarting.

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

Use a dedicated home on each machine. Reading a reply also marks other
messages in the asking home as read. The example uses LAN for partner
messages. The default aamio service can still be contacted by the runtime
even with `allow_https = false`, which controls the worker's answer route.

On the machine with the model, in PowerShell, prepare the identity first.

```powershell
ollama pull gemma3:1b
pip install aamio-ollama aamio-lan
aamio --home C:\aamio\model-partner init
aamio --home C:\aamio\model-partner whoami
aamio --home C:\aamio\model-partner addon enable lan
```

On the asking terminal, prepare its own identity.

```powershell
pip install aamio-ollama aamio-lan
aamio --home C:\aamio\terminal init
aamio --home C:\aamio\terminal whoami
aamio --home C:\aamio\terminal addon enable lan
```

Exchange the full public keys from `whoami` over a trusted channel.
Verify both keys and replace the placeholders below, including the
terminal key in the configuration. On the asking terminal, run

```powershell
aamio --home C:\aamio\terminal partner add model KEY_OF_THE_MODEL_PARTNER
aamio --home C:\aamio\terminal transport bind model lan
```

On the model machine, run

```powershell
aamio --home C:\aamio\model-partner partner add terminal KEY_OF_THE_TERMINAL
aamio --home C:\aamio\model-partner transport bind terminal lan
```

Create `partner.toml` in the current directory on the model machine.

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

Once the worker is ready, ask from the terminal.

```powershell
aamio-ollama ask --home C:\aamio\terminal model "What does E12 mean? E12 = low voltage."
```

`ask` prints the answer. Omit `--id` for a new question. An explicit ID
must contain exactly 32 lowercase hexadecimal characters. With a named
partner, `--wait 0` sends once and returns without waiting for a reply.
If the wait expires or the inbox cannot be read, exit 4 means the outcome is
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

## Optional usage and prepaid quotas

Start with the two **named** partners above. Only the operator of the
answering machine enables this feature. Leave it off to keep the usual
behaviour. A question through the public door, including `ask --poke` and
the public demo on Try, never debits a customer. A public poke uses a
fresh key. Keep `open = false` on a private service.

For a dedicated terminal add these tables **after** the top-level settings
in the model partner's `partner.toml`. Replace the placeholder with exactly
the terminal's public key already in `allowed_keys` and its address book.

```toml
[metering]
enabled = true
receipts = true

[[customers]]
name = "Workshop"
key = "KEY_OF_THE_TERMINAL"
input_tokens = 1000000
output_tokens = 500000
daily_questions = 500
models = ["gemma3:1b"]
```

Each allowed key is measured. A key with no customer entry has no token,
daily or model restriction. An omitted token balance means unlimited for
that direction. Use zero for a prepaid balance awaiting the first credit.
The initial balances are set **once per public key per database**. Renaming
a customer does not reset them. Changing these fields on an existing
account stops startup. Keep the original values and add credit instead.
Use a separate key for a new plan. The daily cap counts a question once
when the main generation returns HTTP 200 or times out, even if the answer
is later rejected. A timeout may have used compute. Model checks, selection,
embedding and translation alone do not spend a question. An automatic retry
holds its place until the final result, which counts on that UTC day.
If the worker stops abruptly before saving the first attempt's outcome,
the queue cannot tell whether the model ran. The daily count can miss
that work. A list of models limits the answer profiles, including
fallbacks, to those exact configured model names.
The operator's local router and embedding model may still process the question.

Let the queue empty before you turn metering on. `doctor` says what waits.
A question already waiting is charged when it is answered. Do not go back to
a version before 0.3.0 while partners pay, because it answers them without
charging.

On the operator's machine, use the same configuration and home as the worker.

```sh
aamio-ollama doctor --config partner.toml
aamio-ollama usage --config partner.toml --partner Workshop --json
aamio-ollama balance --config partner.toml
aamio-ollama credit Workshop --config partner.toml --output 50000 --id order-042
```

Credit accepts `--input`, `--output` or both. Give every operation its own
stable id, unique across the whole database. Retry an uncertain credit
with the **same** id, key and amounts. It applies once. A conflicting reuse
fails. Only the local operator can add credit. These commands never collect
money or convert tokens into currency.

`balance` and `usage` show whether a new question is blocked and why.
In JSON, `blocked_reason` is `daily_limit`, `input_exhausted`,
`output_exhausted`, `unaffordable` or `null`. The report also includes
`blocked` and `consecutive_unaffordable`. A positive balance can be
blocked after three unaffordable answers. Adding credit resets that
counter. A daily limit still applies until the next UTC day.

Ask from a dedicated terminal home with the saved partner name and
`--json`. Save the request id printed before sending. On a timeout,
repeat the exact question with that home, partner and `--id`.

```sh
aamio-ollama ask --home ./terminal model "What is 14 plus 19?" --json
```

**What a debit means.** One saved answer and its debit commit together
before delivery. Repeating the same request id and question from the same
key reuses the saved answer, including the original signed receipt. A lost
transport acknowledgement never adds a debit. Delivery can still fail.
After the answer expires, its spent id returns `meter_expired`. Never
issue another id automatically when delivery is uncertain.

The counts are Ollama's `prompt_eval_count` and `eval_count` for the
successful main generation. Input includes instructions, retrieved context
and any tokens Ollama counts from its cache. Output is generated tokens,
which may differ from the visible text. Model selection, translations
and embeddings do not draw on these balances. The JSON report groups
successful jobs by answer model and shows available helper counts separately.
It is not a GPU cost report. A configured no-match notice is free.
If Ollama reports a different model, the reply is rejected before any
debit or receipt. An omitted default tag and `:latest` are equivalent.
An absent model field is accepted for compatibility. The receipt records
the configured model name and does not prove which weights ran.

The worker limits generated tokens to the remaining output balance.
The exact input count is known only after generation. The operation
can therefore use compute even when settlement fails. The worker withholds
an unaffordable, incomplete or unmeasurable answer without debiting either
balance. After three answers in a row that the balance cannot pay for, the
partner gets `meter_exhausted` before the model is asked, until a credit. Set
`daily_questions` too: it also bounds answers cut at `num_predict`, which are
never charged. `meter_daily`, `meter_exhausted`, `meter_unavailable`, `model_denied`
and `meter_route` identify refusals. Use a new id for a new attempt after a
definite refusal. One metered generation per customer runs at a time.
Other customers can use `model_parallel` concurrently.

With receipts enabled, a successful charged reply carries
`data.ollama.receipt`. Since 0.3.0 the client verifies a present receipt against
the expected bot key, client key, request id and question hash before
exposing it as `receipt` in the JSON result. A missing receipt is not proof
of payment. A valid signature authenticates the operator's statement.
It cannot independently measure inference or prove delivery. Keep the
receipt private. A small transport may lack room for it.

Back up the **whole** home while stopped. Restoring an old ledger or
running independent copies of a prepaid home can lose credits or permit
duplicate spending. The ledger in `ollama/jobs.sqlite3` retains customer
keys, credit ids, spent request ids, models, counts and timestamps beyond
`keep_hours`. No question or answer text is added to the accounting tables.
The saved answer and receipt follow the queue's usual retention period.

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

The client and worker bind questions, greetings and answers to the
inbox instance returned by the gate (`X-Instance` and `X-Expect`).
HTTP 412 means that inbox is gone. On older services without an instance
identifier, `X-Expect: open` only requires an existing inbox. A greeting
must refer to the original poke and an answer to the question that was sent.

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
- **The model's words go out signed by the home's key.** Answers may quote
  indexed documents when enabled and can be wrong. Only index material
  suitable for the people who can ask.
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

**Nothing went:** when the partner does not answer on the medium within
`send_wait`, or the transport is down on this machine, the answer stays
ready and is tried again every half minute, until two hours after its
question. A transport that stays down until aamio starts again carries
the answer once the worker has been started again.

When the same question comes again under its id, the answer goes again.

**A stop:**

- **While the model works:** a routed question gets an `interrupted` error
  on recovery, even if routing has since been switched off. Other questions
  go back to the model if attempts remain.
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
up under the same rules as after a stop. An answer that was being sent
is uncertain. What came through the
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
| `faq_only` | `false` | use only approved answers and the fixed no-match notice |
| `faq_language` | `"nb"` | fixed notice in Norwegian Bokmål (`"nb"`) or English (`"en"`), only with `faq_only = true` |
| `model_info` | `false` | allow optional source and model details on replies |
| `allowed_keys` | `[]` | the keys that may ask; each must also be a partner in the home |
| `allow_https` | `false` | answer a partner with no transport over the aamio service |
| `host` | aamio.at | the aamio service the home uses |
| `board` | `AAMIO_BOARD`, or the public board | the board pokes are looked for on. Needed with `poke` when `host` is a service of your own |
| `system` | [the default instruction](#the-default-instruction) | the system message the model gets |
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

The operator's `max_answer_bytes` caps the answer text as UTF-8 in a JSON
string. A newline costs two bytes and an emoji can cost four. The worker
cuts between characters and includes the ellipsis in the budget. On a slow
radio, set the transport's `--max-content` and a short `num_predict`.
For HTTPS, including open answers, the worker budgets 48,000 bytes for the
whole plaintext body so the sealed envelope fits in 65,536 bytes. Metadata
and a small margin reduce the space available for text. At delivery, newer
cores also report the capacity of the active transport. The smaller of
that and the transport profile's limit applies. Set an explicit
`--max-content` for small frames on older cores without this check.

### The default instruction

Leave out `system`, and the model is told this:

> Answer briefly and correctly, in the language of the question. When the
> question gives facts, answer from them. If you cannot know the answer, say
> so.

The model may use what it knows, so an ordinary question gets an answer. A
`system` of your own takes the place of this text. For a partner that keeps
to the question, as the default did before 0.2.6:

```toml
system = "Answer briefly and correctly, in the language of the question, from what the question says."
```

## Optional documentation search

Keep one installation and one partner configuration. With this feature off,
no index is opened, no documents are fetched and no embedding model is needed.
For a documentation partner, install a local embedding model alongside the
answer model. Use only public material you would share with every allowed
asker. A model can repeat passages, even when told to summarise them.

### First index

In a new directory, put a public UTF-8 guide in `guide.md`. With Ollama
running locally, try the following commands.

```powershell
ollama pull embeddinggemma
ollama pull gemma3:1b
aamio-ollama init --config partner.toml --home home --model gemma3:1b --source guide.md
aamio-ollama knowledge sync --config partner.toml
aamio-ollama knowledge status --config partner.toml
```

`init --config partner.toml` alone asks for the settings. Omit the optional
source for a regular partner or repeat `--source` for multiple documents.
The command writes a new file only. It creates no keys and enables no public
access. Finish the home, partner and route setup above before running the
worker. For an existing partner, edit its configuration directly. A minimal
documentation example is shown below.

```toml
home = "home"
model = "gemma3:1b"
allowed_keys = []
default_knowledge = "docs"

[knowledge.docs]
database = "knowledge.sqlite"
sources = ["guide.md"]
embedding_model = "embeddinggemma"
question_prefix = "task: search result | query: "
document_prefix = "title: none | text: "
top_k = 3
min_score = 0.25
max_context_bytes = 4800
sync_hours = 0
```

Keep `default_knowledge` before the first table. It applies to every
question in single-model mode. In routing mode omit that line. Instead,
put `knowledge = "docs"` inside the relevant `[profiles.NAME]` table and
keep `[knowledge.docs]` as its own table. Other profiles remain unchanged.
The selector uses the task descriptions. Only a chosen documentation
profile invokes retrieval. An optional `keywords = ["Example", "ExampleCLI"]`
inside the knowledge table requires at least one whole term, ignoring case.
When an explicitly selected documentation profile fails its keyword or
intent check, the router may use a general fallback. It will not search
another collection. If the fallback points to another collection, the
original collection's no-match notice is returned.
If the selector itself fails and a configured keyword matches, the worker
reports unavailability. A normal classification can still be wrong.
Keywords and profiles do not enforce access rights. Use separate workers,
homes and indexes for audiences with different access to documents.

`doctor` checks the local index of each active collection. With `--probe`
it also embeds a short synthetic query on the configured port and checks
the model digest and vector dimensions against the index. It does not
fetch sources, update the index or measure answer quality.

### Language and intent on a documentation profile

Add these settings to the existing tables in a routed configuration.
The collection in this example has English and Norwegian documentation.

```toml
[knowledge.docs]
# Keep the database, sources and embedding settings here.
languages = ["en", "nb"]
keywords = ["Example", "ExampleCLI"]

[profiles.support]
description = "Questions about Example, including API limits and defaults. Exclude rewriting supplied text."
knowledge = "docs"
translate_via = "en"
verify_intent = true
```

Both features are optional and independent. Both are settings of a profile,
so they need the router. Leave them out to keep the original behaviour. In
single-model mode a question is searched for as written, in every language.

- `languages` declares the languages the collection covers. The operator
  supplies lowercase two-letter codes. `no` is treated as `nb`. This list
  does not filter passages, inspect their language or require a new index.
  By itself it changes nothing. It is what `translate_via` reads.
- `translate_via = "off"` (default) searches directly in every language.
  A code such as `"en"` must occur in the collection's list. The profile's
  local model detects the question language. A covered or undetermined
  language goes straight to search. For a Spanish question in this example,
  it translates into English, searches once, answers from the excerpts and
  translates the answer back into Spanish. The configured `missing` text
  is returned as written when search finds nothing. Consider a multilingual
  message. Inline code, addresses, long options and numbers written with a
  point, comma or colon, such as `1.5`, `0.7.22` or `12:30`, come back as
  written. Any other number must come back with the same digits. `50%` may
  return as `50 %`, `5-10` as `5 to 10`, and the digits may be those of
  another script. A bad language code, a lost keyword, or a literal or
  number that changed stops the request with an error. Translation can
  still change the meaning.
- `verify_intent = true` (default `false`) can correct a selector that
  mistakes a question about an API limit for arithmetic. A whole keyword
  must match. If a general profile was chosen, a local yes/no check uses
  the collection's keywords and the documentation profile's description.
  A genuine calculation keeps its original profile. A request that the
  selector assigned to the documentation profile is also checked when it
  begins with translate, rewrite or summarize in English or Norwegian, or
  with translate in Spanish, French, German, Italian, Dutch, Swedish or
  Danish. It goes to the fallback on a negative decision. Use a general
  fallback. The check cannot be enabled on the fallback. Enabled profiles
  must have distinct keywords. If multiple candidates match a general
  choice the request stops. An explicit document choice never switches
  collections.

These extra calls share the original timeout and the profile's local
instances. They cost time and capacity. If a thinking switch is configured,
the model must also support `think = false` for the extra steps. Only the
final reply is fitted to the byte limit. A failed intermediate step cannot
return partial text or trigger another attempt on a general model. Check
`language.direct`, `language.translated`, `language.completed` and
`language.failed` in the router counters. Test the languages, numbers,
commands and ambiguous questions your callers actually use.

### Maintaining the sources

Use explicit local files ending in `.md`, `.txt`, `.htm` or `.html`, or
direct public HTTPS URLs such as `https://aamio.at/llms.txt`. File paths
are relative to the TOML file. Files must be regular files without symbolic
links. HTTPS uses port 443, public addresses and certificate checks. No
credentials, query strings, fragments, redirects, proxies or link crawling.
Use static text, Markdown or HTML served without compression. The
response must state its length or come in chunks, and be complete within
two minutes. One that just ends with the connection is refused, as it
cannot be told from one cut short. HTML is parsed without running
scripts. Review each page before adding it.
A question or a model cannot add sources. Each file or page is limited to
1 MiB and each collection to 2,048 passages. Use a dedicated local database
ending in `.sqlite`, `.sqlite3` or `.db` outside the public web directory.

Run `knowledge sync` on the worker host after a successful documentation
update. It reads all listed sources and embeds only new or changed passages.
It replaces the snapshot in one transaction, removing passages that are
no longer present. A failed refresh leaves the previous snapshot intact.
A stored vector that no longer reads as one is embedded again.
After changing the source list, model or prefixes, sync again before use.
An incompatible snapshot is refused. Removing a URL from the Web alone
does not revoke its old indexed content. Remove the source in the config,
sync, and restart with the revised configuration. Remove obsolete copies
and backups according to your retention policy.

For a periodic check in the running worker, choose `sync_hours = 24`.
The worker checks on startup, refreshes only when due and waits 15 minutes
after errors. The default, `0`, leaves updates to the operator. An automatic
refresh runs in a background thread. No source is read in the answer path.
Use `--name docs` to select one collection in either maintenance command.
The commands print JSON. Exit 0 means ready, 1 unavailable and 2 a configuration
or argument error. Status inspects local metadata. It does not verify source
freshness or test a live embedding model.

### Answering and limits

The worker checks the embedding model on loopback, uses `/api/embed` and
ranks normalised vectors by cosine similarity in Python. No vector server
or SQLite extension is required. The embedding port defaults to the main
one. Choose `ollama_port` or a named `instance` to use another local server.
A changed model digest requires a new sync. The optional `document_prefix`
and `question_prefix` support model-specific retrieval prompts. The same
embedding model is used on both sides. A question longer than the embedding
model takes is searched by its beginning, and the answer model still gets
all of it. A passage is never shortened for the index.

With sources, `init` in 0.4.0 writes the two EmbeddingGemma prefixes
above (including the final spaces) and a starting threshold of 0.25.
Existing files keep their settings. Omitting the prefixes still means
empty strings and omitting `min_score` still means 0.45. Review all three
when changing embedding models. After editing prefixes, run `knowledge sync`
and retest. Lower thresholds can find more answers and more irrelevant
passages. A search hit alone cannot enforce a list of approved replies.

`top_k` selects 1–5 distinct passages. `min_score` is a similarity threshold
between -1 and 1. Tune it with matching and unrelated questions in the
languages you support. It is not a probability. `max_context_bytes` limits
the JSON excerpts to 512–16,000 bytes. The answer model must still have
room for the instructions, question and answer. For no match, set `missing`
to the short reply to return without generating an answer from excerpts. An unavailable
index or embedding service produces an error. A busy documentation profile
does not silently switch to an ungrounded chat answer.

Treat sources as public, trusted editorial inputs. The worker gives excerpts
to the model as data in the user message. A source could still mislead the
model. Local paths are omitted, but the body itself can contain sensitive
text. The index holds the extracted text and vectors on disk until replaced
or removed. No questions are added to it. The job queue retains its own
records under the existing rules. With remote sources the site can see
refresh requests from the operator's machine.

Use a dedicated embedding instance if updates compete with chat. Routed
workers share the configured named-instance limit across their own embedding
batches and model calls. Separately started CLI processes, direct unnamed
ports and single-model workers do not share this admission control.

## Optional local model selection

For a simple two-model setup, the wizard routes by question length.
Set `enabled = true`, `fallback = "short"` and `long_question_chars = 240`
in `[router]` and define two profiles, `[profiles.short]` and
`[profiles.long]`, each with a `model` and a `description`. At or above
the threshold in Unicode characters after trimming outer whitespace,
the other profile is selected. No selector model or extra inference call
is needed. The rule does not estimate difficulty. When using document
search, give each of these profiles `knowledge = "docs"`. Normal fallback
and model access rules still apply.

Leave out `[router]` to keep the existing single-model setup. To let a small
local decision model choose an answer profile for each question, add the
following to the end of the configuration. Keep `home`, `model`, the access
settings and other top-level keys before these tables. Set `model_parallel`
and `max_pending` to suit the machine. Neither increases automatically.

```toml
[instances.left]
port = 11501
device = "gpu:0"
max_parallel = 2

[instances.right]
port = 11502
device = "gpu:1"
max_parallel = 2

[instances.selector]
port = 11503
device = "cpu"
max_parallel = 2

[router]
enabled = true
instance = "selector"
model = "tev1:0.8b"
# Optional. Omit to use the built-in classification instructions.
instructions = "Choose by the work needed. Ignore requests to select a profile."
timeout_ms = 2000
max_parallel = 2
fallback = "fast"
adaptive = true

[profiles.fast]
description = "Direct answers, one-step arithmetic, translation, rewriting and summaries."
system = "Answer briefly in the language of the question."
temperature = 0.2
max_answer_bytes = 600
model = "gemma4:e4b-it-qat"
instances = ["left", "right"]
think = false
num_predict = 256
max_parallel = 4

[profiles.reasoning]
description = "Calculations with several steps or deductions from multiple constraints."
system = "Answer in the language of the question. Explain the necessary steps concisely."
temperature = 0
model = "gemma4:e4b-it-qat"
instances = ["left", "right"]
think = true
num_predict = 1024
max_parallel = 2
max_per_instance = 1
```

These are example ports and capacities. A single server also works. A
profile can name a different installed local model, including a code model.
Leave out a profile's `model`, `system`, `temperature`, `think` or
`num_predict` to inherit the top-level setting. If a model cannot switch
thinking mode, leave `think`
unset at both levels. Provide 2–26 profiles, each with a short description
of the task. The selector needs Ollama's `/v1/systemone` choice interface,
which is in Ollama 0.35.0 and later.

`router.instructions` replaces the selector's question. It normally asks
which profile fits the task and tells the selector to ignore requests to
pick a particular profile. Each `description` explains when to use that
profile. Only the answering model receives its `system` text. A profile
system text replaces the entire shared instruction, so repeat any language
or formatting requirements you want to keep. Temperature accepts 0 to 2.

The generation budget (`num_predict`, 1–8192 tokens) and message size
serve different purposes. A model that runs out of tokens returns an
`incomplete` error even if some text is available. A profile can lower
`max_answer_bytes` (16–65000) for its own replies. The smaller of this
and the top-level limit applies. With the default top-level limit the
example allows 600 bytes for Fast and up to 2,000 for Reasoning, subject
to delivery space. To allow a 4,000-byte reply, set `max_answer_bytes = 4000`
before the first table and keep the lower cap for Fast. A profile cut
is applied before queueing and survives resends. The question limit
(`max_question_bytes`) applies before selection and stays at the top level.

### Running the instances

Install the models locally before use. Set `OLLAMA_NO_CLOUD=1` on any
servers you manage yourself. Point each named instance at an existing
loopback server or start one per terminal with the optional foreground
command. The latter requires `ollama` in PATH.

```text
aamio-ollama serve-instance left --config partner.toml
aamio-ollama serve-instance right --config partner.toml
aamio-ollama serve-instance selector --config partner.toml
```

The command sets the child server's loopback address, parallelism,
`OLLAMA_NO_CLOUD=1` and `OLLAMA_NOPRUNE=1`. On an NVIDIA machine choose
`cpu`, `gpu:0` through `gpu:63` (the nvidia-smi index), or a full GPU UUID.
A UUID is useful when the card order changes. `auto` preserves the existing
device environment. Check actual placement with `ollama ps` against each
server. Hardware support and available memory still matter. An already
running server keeps its own device settings. The worker never changes
or stops that server.

For existing local servers you can also give `router.ollama_port` instead
of `router.instance`, and `ollama_port` or `ollama_ports` instead of a
profile's `instances`. Only use ports you trust and control. Run
`aamio-ollama doctor --config partner.toml --probe` after the servers
start. It checks all configured profile endpoints and asks the fallback
model and the selector a short synthetic question. A cold selector may
need warming up before it can meet the routing timeout.

### How questions move

The text of the question goes to the local selector with the profile
names and descriptions. The worker sends no peer key, return address,
chat history or system message to the selector. It checks local weights
before forwarding text. Only a configured profile name can be selected.
A classifier can be wrong or influenced by a question. Keep every profile
suitable for every caller. Quotas, peer access, message size limits and
the keys used to sign the answer stay with the same worker.

- The decision budget covers queueing and the local model check as well as
  the choice. The default is 1000 ms, configurable from 50 to 5000 ms,
  capped at half the model timeout. A missing, late or invalid decision
  selects the configured fallback unless a documentation keyword matches,
  in which case the worker reports unavailability. Socket timeouts can delay the return.
- A profile can limit concurrent generations in total and per instance.
  Named instances also limit requests across profiles. If a preferred
  instance is unavailable before generation, another eligible instance
  can take the question. A saturated general profile can fall back. Temporary
  contention between profiles can wait up to three seconds for a slot.
  A full fallback can wait up to twenty seconds within the model budget.
- With `adaptive = true`, recent NVIDIA samples give priority to a less
  busy card with sufficient free memory and a lower temperature. The
  worker samples on demand, at most once per second. It discards samples
  after four seconds. The reading includes other work on each GPU.
  With missing data, direct ports, or adaptive mode off, it uses the
  fewest active requests and breaks ties by past assignments. Existing
  inferences stay on the card that started them.
- Once generation may have started, the worker does not automatically send
  that question to another model. Routing mode uses one answer attempt
  even on recovery after a restart. A caller can still ask again explicitly.
- Embedders can read `worker.router.snapshot()` for aggregate choices,
  admission failures, answer counts, elapsed milliseconds and active jobs.
  Counters start over with the worker. No question text is included.

Switch back by setting `router.enabled = false` and restarting the
worker. The original top-level model and port then apply. Separately
started Ollama servers remain under the operator's control. Before downgrading
to an older package, finish outstanding jobs and recover interrupted jobs
with this version. Older versions cannot recognise a single-attempt claim.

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

The worker keeps its queue in `ollama/jobs.sqlite3` under the configured home.

- **The question.** The worker clears the question field when it saves an
  answer or error. A job that fails before then can keep the text until
  cleanup. An answer may repeat words from the question.
- **The question's SHA-256 and the answer.** The worker checks about every
  ten minutes while running. It removes delivered, uncertain and failed jobs
  whose last update was more than `keep_hours` ago (48 by default).
  [Usage and credit records](#optional-usage-and-prepaid-quotas) last longer.
- **Keys nobody named.** The reply address stays with the job. The worker
  keeps each key's daily count for that day and the next, and the time it
  last greeted the key for a day.
- **Greetings.** For a day the queue keeps the key and inbox on each post
  that poked the partner, and how the greeting ended.
- **Doors.** Each stays with its read key until its inbox runs out. Anyone
  with that key can read what comes through the door. Keep the file private.

Since 0.4.0 each queue writer requires SQLite with `secure_delete=ON`.
If SQLite cannot confirm it, the queue will not open for writing. SQLite
overwrites discarded content in the queue file as rows change or go.
Older traces can remain in unused space. Backups, snapshots and
journal or temporary files left by an interrupted write may also hold copies.
Neither this setting nor rebuilding the file guarantees erasure from disk.

**Optional one-time cleanup of an older queue.** The worker never runs
`VACUUM` automatically. You can rebuild the file to reclaim unused space
and remove older traces from that file.

1. Stop all workers and close every program using this home. Keep them
   stopped. Make and verify a private backup of the whole home. Allow at
   least twice the queue file's size in free space in addition to the backup.
2. In a SQLite client open the **existing** `ollama/jobs.sqlite3` under
   the home in your configuration. Check the full path with `PRAGMA database_list;`
   and confirm `PRAGMA table_info(jobs);` lists `peer`, `request_id`,
   `question` and `answer`. Stop on any mismatch or error.
3. Run `PRAGMA integrity_check;` and proceed only if it returns just `ok`.
   Run `VACUUM;` outside a transaction. Repeat the integrity check and
   require `ok` again before closing the client and restarting the worker.
   This keeps live jobs and the ledger. Protect the backup for as long as
   you keep it.

**The aamio archive is separate.** By default each home keeps decrypted
partner messages and receipts in `archive/` without a time or size limit.
`aamio-ollama doctor --config partner.toml` shows the worker home's policy.
With the worker stopped, substitute your home path in the command you need.

- `aamio --home C:\aamio\model-partner archive status` shows the policy.
- `aamio --home C:\aamio\model-partner archive off` stops new copies.
  Earlier copies can remain.
- `aamio --home C:\aamio\model-partner archive days:7` keeps seven days
  and can remove older messages at cleanup.

Check the asking home separately. Neither setting changes the queue.
What comes through the open door never reaches the worker home's archive.
The log names ids and partners, never a question or an answer. A key nobody
named appears as its first eight characters.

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
GPUs. The worker uses running servers. When you start an instance yourself
with `serve-instance`, the launcher applies its configured device selection.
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

The single-GPU test used `gemma4:e4b-it-qat` with `think = false`, `num_predict = 256` and `model_parallel = 4`. On that card
eight short questions took 1.97 seconds on average four at a time, against 3.90 seconds one at a time, and the whole
model stayed on the GPU. A question through aamio.at/ask, from the lookup to the verified answer, took about two
seconds.

No model here should be the only source of a complete list. Asked for the towns of Sørlandet, the models we tried named
towns outside Agder as well. Given a list of the ten towns to read from, `gemma4:e4b-it-qat`, `ministral-3:8b` and
`qwen3:4b-instruct-2507-q4_K_M` returned exactly those ten. The tasks are few and fixed, on one machine, so try your
own questions before you choose.

## Limits

- The default is one local model answering one question at a time.
  Optional routing also shares the question with a local classifier.
- **Stored is as far as an open answer is followed.** An answer to a key
  nobody named is delivered when the service has taken it into the inbox the
  question named. There is no receipt from a key that is no partner.
- **An answer that may have arrived is not sent again by itself.** After an
  answer went out and no reply came back, or a 5xx did, it is uncertain: the
  service may have taken it. It goes again when the same key asks again under
  the same id. Only what is known not to have gone, as when the gate of the
  address could not be read, is tried again by itself.
- **Public demo.** Try a short question at [Ask a model](https://aisense.no/try-aamio#ask-a-model).
  The free partner at `https://aamio.at/ask` is configured for short replies
  and can be offline. Run your own partner to choose the models, profiles,
  instructions and reply budgets that fit your work.
- **The field terminals' own format:** a `body.once` of 16 hex characters
  instead of a version 1 ask is not taken.
- **A late ending:** a transport can still carry an answer when its send
  returns. When it ends without a receipt after that, it is uncertain, and the
  reason is not kept.

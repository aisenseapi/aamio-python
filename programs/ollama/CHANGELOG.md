# Changelog

aamio-ollama. Dates are the day the version was committed; it is tagged on
release, and the two are the same day. Every entry says what changed for
somebody using it.

## 0.4.1 - 2026-12-30

- Use `aamio-ollama share --lang en` for setup and invitations in English.
  The browser also has a language selector. Norwegian Bokmål remains the
  default. To start in the terminal, type `SHARE` in English or `DEL` in Norwegian.
- An open bot on the default public service can invite someone straight to
  **My bot** in Try. The recipient still checks the key before asking.
- Choose the fixed FAQ-only reply with `faq_language = "en"` or `"nb"`.
  Existing configurations keep the Norwegian reply. A new English wizard
  setup also uses English for a document search with no match.

## 0.4.0 - 2026-12-30

- Set up a private or open worker with `aamio-ollama share`. Use `--terminal`
  without a browser, `--no-browser` for a local URL, or `--config` to resume.
  Try a local answer before explicitly starting a share.
- Match approved FAQ replies before inference. Allow a standalone FAQ
  without Ollama, or use model generation and document search on a miss.
- Choose between two local models by question length without a selector.
  Keep the existing profile selector for task-based routing.
- Optionally disclose the source and selected model on a complete answer.
  Preserve those details on retry and keep optional declarations off by default.
- Accept public keys beginning with a dash in ask, credit, balance and usage.

- Show the next setup command after `init` and a successful `doctor`.
  Report the effective plaintext archive policy for named partners and
  explain how to limit it separately from the queue.
- Enable and verify SQLite secure deletion on every queue connection
  before schema upgrades. Older free space and external copies can remain.
- New `init` configurations with documents use EmbeddingGemma search
  prefixes and `min_score = 0.25`. Existing configuration defaults are
  unchanged. `doctor` suggests missing prefixes for active collections.

- Reject empty questions, empty or invalid request IDs and invalid wait
  settings before sending. Stop automatic resends at the deadline. A read
  failure after sending reports an unknown outcome and the ID to retry.
  The CLI warns when a reply shares its batch with unrelated messages.
- Bind open questions, greetings and replies to the inbox checked before
  writing. Check that each reply refers to the right question. Keep the
  public `/ask` shortcut on the public service. Requires aamio 0.7.28
  or later in the 0.7 series.
- Count main generation once against the daily limit, including timeouts
  and answers rejected during translation. A failed model check alone
  uses no quota. Keep the place across automatic retries. Refuse answers
  that report a conflicting model before charging or signing a receipt.
- Show blocked balances and reasons in `balance` and `usage`. Warn in
  `doctor` about allowed keys with no customer limits. Existing accounts,
  credits and stored answers carry over on upgrade.
- `doctor --probe` now tests the embedding service for each active index.
  Rejecting a selected documentation profile can no longer redirect the
  question to a different collection.
- The two-machine setup now creates both identities before exchanging
  keys and binding routes.

## 0.3.0 - 2026-12-29

- Optional local accounting for named partners. Track main input and
  output tokens, set daily and model limits and top up prepaid balances.
  Inspect them with `usage` and `balance`. A repeated `credit --id` is safe.
- Save the debit with the answer and optionally return a signed usage
  receipt. A resend keeps the original receipt. Spent ids outlive answers.
  The ledger retains accounting metadata until the operator removes it.
- The daily limit counts every question the model worked on, charged or not.
  After three answers in a row that a balance cannot pay for, the partner is
  refused before the model is asked, until a credit.
- Metering is off by default. The public door keeps its existing free
  limits. No change is required in Try or the core.
- Let the queue empty before you turn metering on. A question already waiting
  is charged when it is answered. Do not go back to an older version while
  partners pay, because it answers them without charging.

## 0.2.6 - 2026-12-24

- **Change on upgrade.** A partner with no `system` of its own now answers
  ordinary questions too. The default told the model to answer from what the
  question says, and `gemma4:e4b-it-qat` then refused a sum or a capital city:
  "The question does not state what 14 plus 19 is." The model is now told to
  use the facts a question gives, and to say so when it cannot know the
  answer. A `system` of your own works as before, and the README has the line
  that keeps a partner to what the question says.

## 0.2.5 - 2026-12-19

- Declare the languages covered by a local collection. A documentation
  profile can translate other questions via one of those languages and
  translate the answer back. A separate optional intent check can recover
  a documentation question mistaken for arithmetic. Both default to off.
- Create a new configuration with `init`. Public access stays off.
- Optionally answer from public documents with a local SQLite index and
  Ollama embeddings. Use `knowledge sync` after changes or opt into
  scheduled refresh. Check the index with `knowledge status`.
- Override the selector's instructions and each answer profile's system
  message, temperature and byte limit. Omitted settings retain their defaults.
- Reserve room for metadata and sealing on large answers over the service.
- Optional local selection between answer profiles, with bounded parallelism,
  a fallback profile and a single generation attempt for routed questions.
  An interrupted routed question stays interrupted even if routing is
  switched off before the worker restarts.
- Named local Ollama instances, an explicit foreground launcher and optional
  NVIDIA load-aware assignment. Existing single-model configurations still work.
- An answer whose transport is down when it is ready is kept and tried again
  every half minute, until two hours after its question, as one the partner
  did not take on the medium already was. A transport that stays down until
  aamio starts again no longer ends the answer at once: it goes when the
  worker has been started again.

## 0.2.4 - 2026-12-18

- **Change on upgrade.** When `keep_alive` is omitted, Ollama is asked to
  keep the model loaded after a call, including a doctor probe. This can
  reserve GPU memory while idle. Set `keep_alive = "30m"` to restore the
  previous default. `run` and `doctor` accept `--keep-alive` for a one-time
  override. Existing explicit settings still apply.

- An open partner with no named partners wakes as soon as its listener
  reports a poke or a question. This removes up to two seconds of idle
  waiting at each step. Partners with named keys retain their usual wait.
- Set `model_parallel` to let a single worker ask the local model several
  questions at once. The default is one. Existing queue limits and quotas
  still apply. Answers may finish in any order.
- Set `think = false` or `true` on models that advertise the option. Omit
  it to keep the model's own default. The worker and `doctor --probe`
  both check support before sending a question.
- A response cut short by the generation limit goes to the asker as the
  part that came, with `Avkortet: ` first, and stays an error: `kind` is
  `error` and `code` is `incomplete`, so `aamio ask` ends with exit 3 and no
  agent takes it for a whole answer. When no text came, the usual
  `incomplete` error goes. Invalid Unicode in a response ends with
  `invalid`. Neither is retried automatically.

## 0.2.3 - 2026-12-17

- Pass `https://aamio.at/ask` to `ask --poke` to use the partner selected
  by aamio.at. A full contact link or public key still pins the partner
  without a lookup.
- Ask an open partner with a full public poke link. The same link keeps
  working when the owner changes the model and keeps the identity.
  `doctor` prints that link for an open partner on the public service.
- A named partner can explicitly retry the same question after an unavailable
  or missing model. Automatic copies do not start new attempts.
- A question at the door that finds the queue full is told so with the error
  `busy`, once a day for each key as the quota notice is, instead of waiting
  out its whole time for nothing. Once the notice has gone, the same id asked
  again is taken if there is room. A full queue is counted among the refusals,
  for named partners too.
- Show an explicit first HTTP 403 immediately. Clarify silent timeouts and
  show operators how to compare LAN settings.

## 0.2.2 - 2026-12-14

- **A second start no longer touches the queue of the one that runs.** A
  partner started a second time on the same home was refused with
  `home_in_use`, but only after it had opened the queue and recovered it as if
  the first had stopped: a question being answered went back to waiting, and
  an answer or a greeting being sent was marked as uncertain while the first
  process was still sending it. The home is now taken before the queue is
  opened, so a refused start changes nothing, and the next real owner still
  recovers what the last one left. Found by a review of 14 December 2026.

## 0.2.1 - 2026-12-05

- **A write the queue could not finish no longer stops it.** When something
  else held the queue's file past the timeout, as a program the operator reads
  the queue with, the write that came then failed and left its transaction
  open, and every write after it failed until aamio-ollama was started again.
  The write is now undone, and the state of the job in the queue says what is
  done again.
- The README says how long the same question gets the same answer: as long as
  the job is kept, 48 hours by default.

## 0.2.0 - 2026-12-05

- **The open mode.** With `open = true` a key nobody named may ask. It writes
  to the door, an inbox the partner opens for itself at the aamio service, and
  is answered at the address its question names, sealed to the key that asked.
  Nothing a key nobody named sends comes through the home. Off unless it is
  turned on.
- **Pokes.** With `poke = true` the partner answers a poke for its key with a
  greeting that names the door, once in five minutes to a key. One post gets
  one greeting, kept by the id of the post: one that is known not to have gone
  is tried twice more, also after a start, and one that may have arrived is
  not sent again. `board` names the board the pokes are looked for on.
- **What may have arrived is not sent again by itself.** An answer or a
  greeting that went out and got no reply, or a 5xx, is uncertain. An answer
  goes again when the same key asks again under the same id.
- **Bounded by the one who runs it:** questions in a day for one key and for
  all (`open_daily_per_key`, `open_daily_total`), the proof of work the door
  requires (`open_gate_bits`), and the most that is done for one message that
  goes out (`open_work_bits`). An answer to an address that requires more is
  not sent.
- **`aamio-ollama ask --poke KEY "question"`** asks an open partner from a key
  and an inbox made for the one question, and uses no home. Every run is a new
  asker. With `--host` the board is named too, with `--board`.
- **The messages:** an ask at the door names `reply_to`. A sealed message
  there with a text and no `data.ollama` is a question under the start of its
  envelope's hash. The greeting is `kind` `hello`. Two error codes more,
  `quota_key` and `quota_total`.
- **Partners come first.** Questions that come through the door wait in a
  queue of their own, as long as `max_pending`, and a partner's question goes
  to the model before any of them.
- **`ask` prints an answer without its control characters,** other than line
  breaks and tabs. `--json` gives it as it came.
- **A turn that failed no longer leaves a question waiting for the next
  start.** When the model's answer could not be written to the queue, the
  question goes to the model again at the next turn. An answer that was being
  sent is uncertain until it is asked for. The log says such a failure in the
  queue's own words, and any other by the file and line it was raised at.
- **The queue** made by 0.1.0 is brought along as it is. 0.1.0 does not open
  it after that, and says which schema it found.
- It needs aamio 0.7.6 or later.

## 0.1.0 - 2026-12-01

- **The first version:** a local Ollama model answers the aamio partners you
  name. It follows the design note of 28 November 2026.
- **Three commands:**
  - `aamio-ollama run` answers until stopped.
  - `aamio-ollama doctor` checks the configuration, the home, each key's
    route, Ollama and the model. With `--probe` it also times one test answer.
  - `aamio-ollama ask` asks and waits for the answer.
- **Version 1 of the messages:** an ask carries `data.ollama` with a random id.
  The answer carries the same id, `re` and the program mark.
- **One answer per question:** a question asked again under its id gets the
  answer made already, and the model is not asked again. Another question
  under the same id is never answered.
- **Who may ask:** only keys in `allowed_keys`, sealed and verified. An answer
  goes back only over a sealed route.
- **Receipts of kind 3 and 4:** after kind 3 the answer goes again at once in a
  new session. After kind 4, and after tries without a receipt, it waits until
  the question comes again.
- **A stop:** Ctrl+C, SIGTERM and, on Windows, Ctrl+Break stop `run` after the
  turn it is in. The model's work is redone at the next start. An answer that
  was being sent is uncertain until it is asked for.
- **Asked again soon:** a question asked again within `resend_gap` of its answer
  gets it again when the gap has passed.
- **What is kept:** the queue keeps a question's text only until the model has
  answered it. The log names no question and no answer.
- **Only a model on this machine:** before each question Ollama must say that
  the model's weights are here. A model Ollama runs in its cloud is never
  asked, and the asker gets the error `cloud`. `run` does not start with one,
  and `doctor` says so.

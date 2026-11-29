# Changelog

aamio-ollama. Dates are the day the version was committed; it is tagged on
release, and the two are the same day. Every entry says what changed for
somebody using it.

## 0.1.0 - 2026-11-29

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

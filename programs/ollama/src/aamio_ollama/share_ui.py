"""One guided setup, usable over loopback or entirely in a terminal."""

from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import secrets
import socket
from socketserver import TCPServer, ThreadingMixIn
import sys
import threading
import time
import webbrowser

from aamio.crypto import b64url, hash_prefix, is_key, unb64url

from . import client, protocol, share
from .share_language import LANGUAGES, language, tr, using
from .share_session import Session, ShareError

INDEX = Path(__file__).with_name("share.html")
MAX_BODY = 128 * 1024
FIELDS = {"/models": set(), "/facts": {"model"}, "/preview": {"draft", "question"},
          "/review": {"draft"}, "/start": {"confirm"}, "/stop": set(), "/status": set()}


def ask_url(state):
    """Session only issues a contact URL on the default public host and board."""
    key = state.get("key")
    if not (state.get("running") and state.get("open") and is_key(key)):
        return ""
    if b64url(unb64url(key)) != key or state.get("url") != client.poke_url(key):
        return ""
    return f"https://aisense.no/try-aamio#ask-a-model&to={hash_prefix(key)}&key={key}"


class _Server(ThreadingMixIn, TCPServer):
    daemon_threads = True
    request_queue_size = 4

    def __init__(self, session, lang="nb"):
        if lang not in LANGUAGES:
            raise ValueError("Unsupported wizard language")
        self.lang = lang
        self.session = session
        self.token = secrets.token_urlsafe(32)
        self.review = None
        self.slots = threading.BoundedSemaphore(8)
        self.busy = threading.Lock()
        super().__init__(("127.0.0.1", 0), _Handler)
        self.server_name, self.server_port = self.server_address
        self.authority = f"{self.server_name}:{self.server_port}"
        self.origin = "http://" + self.authority

    def process_request(self, request, client_address):
        # Også uferdige HTTP-forespørsler bruker en plass.
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            request.settimeout(8)
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        # Ikke skriv forespørselen eller lokale feildetaljer til terminalen.
        pass


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


class _Handler(BaseHTTPRequestHandler):
    def handle_one_request(self):
        with using(self.server.lang):
            super().handle_one_request()

    def log_message(self, *args):
        pass

    def _send(self, status, body, content_type):
        self.close_connection = True
        self.send_response_only(status)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                         "img-src data: blob:; connect-src 'self'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, result):
        self._send(status, json.dumps(result, ensure_ascii=False).encode("utf-8"), "application/json")

    def send_error(self, code, message=None, explain=None):
        self._json(405 if code == 501 else code, {"error": tr("Forespørselen støttes ikke.", "Unsupported request.")})

    def _local(self):
        # Nettleseren sender vanligvis ingen Origin når man åpner selve siden.
        origins = self.headers.get_all("Origin", [])
        return (self.headers.get_all("Host") == [self.server.authority]
                and (origins == [self.server.origin] or (self.command == "GET" and not origins)))

    def do_GET(self):
        if not self._local():
            return self.send_error(403)
        if self.path != "/":
            return self.send_error(404)
        try:
            page = INDEX.read_bytes()
        except OSError:
            return self._json(500, {"error": tr("Fant ikke share.html. Kontroller installasjonen av aamio-ollama.",
                                                "Could not find share.html. Check your aamio-ollama installation.")})
        if language() == "en":
            page = page.replace(b'<html lang="nb">', b'<html lang="en">', 1)
        self._send(200, page, "text/html")

    def _reject(self, status):
        if status == 413:
            self._json(status, {"error": tr("Forespørselen er for stor. Kort ned teksten.",
                                            "The request is too large. Shorten the text.")})
        else:
            self.send_error(status)
        # On Windows, closing with a body still in flight can reset the
        # connection and lose the rejection. Finish sending, then discard
        # a bounded amount without interpreting untrusted framing or JSON.
        try:
            self.connection.shutdown(socket.SHUT_WR)
            deadline = time.monotonic() + 0.2
            remaining = MAX_BODY
            while remaining and (timeout := deadline - time.monotonic()) > 0:
                self.connection.settimeout(timeout)
                chunk = self.rfile.read1(min(16384, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
        except OSError:
            pass

    def do_POST(self):
        if not self._local() or self.headers.get_all("X-Aamio-Share") != [self.server.token]:
            return self._reject(403)
        langs = self.headers.get_all("X-Aamio-Language", [self.server.lang])
        if len(langs) != 1 or langs[0] not in LANGUAGES:
            return self._reject(400)
        with using(langs[0]):
            self._post()

    def _post(self):
        if self.path not in FIELDS:
            return self._reject(404)
        if (len(self.headers.get_all("Content-Type", [])) != 1 or self.headers.get_content_type() != "application/json"
                or "Content-Encoding" in self.headers or "Transfer-Encoding" in self.headers):
            return self._reject(415)
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
            return self._reject(400)
        if len(lengths[0]) > len(str(MAX_BODY)) or int(lengths[0]) > MAX_BODY:
            return self._reject(413)
        try:
            size = int(lengths[0])
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
            if not isinstance(data, dict) or data.keys() != FIELDS[self.path]:
                raise ValueError
        except (ValueError, RecursionError):
            return self.send_error(400)

        exclusive = self.path not in ("/status", "/stop")
        if exclusive and not self.server.busy.acquire(blocking=False):
            return self._json(429, {"error": tr("En annen prøve pågår. Vent til den er ferdig.",
                                                "Another check is in progress. Wait for it to finish.")})
        try:
            status, result = 200, self._run(data)
            if self.path in ("/start", "/status") and (link := ask_url(result)):
                result = {**result, "ask_url": link}
        except (share.ShareInput, ShareError) as error:
            status, result = 400, {"error": str(error)}
        except Exception:
            status, result = 500, {"error": tr("Kunne ikke fullføre. Sjekk Ollama og delingsmappen.",
                                               "Could not finish. Check Ollama and the sharing folder.")}
        finally:
            # A browser may act on this response before the connection has closed.
            if exclusive:
                self.server.busy.release()
        self._json(status, result)

    def _run(self, data):
        server = self.server
        if self.path == "/models":
            return {"models": share.installed()}
        if self.path == "/facts":
            return share.facts(data["model"])
        if self.path == "/preview":
            return share.preview(data["draft"], data["question"])
        if self.path == "/status":
            return server.session.status()
        if self.path == "/stop":
            server.review = None
            return server.session.stop()
        if self.path == "/review":
            server.review = None
            _, content, doc, info = share.build(data["draft"])
            ticket = secrets.token_urlsafe(24)
            server.review = (ticket, content, doc, time.monotonic(), language())
            return {"config": content, "document": doc, "details": info, "ticket": ticket}
        if self.path == "/start":
            approved, server.review = server.review, None
            if (not approved or approved[0] != data["confirm"] or time.monotonic() - approved[3] > 900
                    or approved[4] != language()):
                raise share.ShareInput(tr("Se gjennom delingen på nytt før du starter.",
                                          "Review the settings again before you start sharing."))
            return server.session.start(approved[1], approved[2])
        raise ValueError


def _yes(prompt):
    return input(prompt + tr(" [j/N] ", " [y/N] ")).strip().casefold() in ("j", "ja", "y", "yes")


def _number(prompt, default, maximum):
    while True:
        number = input(f"{prompt} [{default}] ").strip()
        if not number:
            return default
        if number.isascii() and number.isdigit() and len(number) <= 10 and 1 <= int(number) <= maximum:
            return int(number)
        print(tr(f"Velg et heltall fra 1 til {maximum}.", f"Enter a whole number from 1 to {maximum}."))


def _select(names, prompt):
    for i, name in enumerate(names, 1):
        print(f"  {i}. {name}")
    return names[_number(prompt, 1, len(names)) - 1]


def _terminal_draft():
    print(tr("Del en modell · Ctrl+C avbryter. Ingenting deles før du skriver DEL.",
             "Share a model · Ctrl+C cancels. Nothing is shared until you type SHARE."))
    draft = {"approved": [], "only": _yes(tr("Bare godkjente FAQ-svar uten Ollama?",
                                              "Use approved FAQ answers only, without Ollama?"))}
    if not draft["only"]:
        names = share.installed()
        if not names:
            raise share.ShareInput(tr("Fant ingen svarmodell. Sjekk ollama list eller velg bare FAQ.",
                                      "No chat model found. Check ollama list or choose FAQ only."))
        draft["model"] = _select(names, tr("Velg svarmodell", "Choose a chat model"))
        if len(names) > 1 and _yes(tr("Velg automatisk en annen modell for lange spørsmål?",
                                      "Automatically switch to a different model for long questions?")):
            draft["second"] = _select([n for n in names if n != draft["model"]],
                                      tr("Modell for lange spørsmål", "Model for long questions"))
            draft["threshold"] = _number(tr("Bytt fra og med antall tegn", "Switch at this many characters"),
                                         share.DEFAULT_LIMIT, 4096)
        if _yes(tr("Ta med modellinfo i svar?", "Include model information in replies?")):
            draft["info"] = True
            print(tr("Lokale data for hovedmodellen:", "Local details for the main model:"), share.facts(draft["model"]))
            if _yes(tr("Oppgi mer om opphav og bruksvilkår?", "Add details about the model's origin and terms of use?")):
                prompts = (tr("Utvikling", "Development"), tr("Grunnmodell og versjon", "Base model and version"),
                           tr("Utvikler", "Developer"), tr("Tilpasning og treningsdata", "Fine-tuning and training data"),
                           tr("Andre komponenter", "Other components"), tr("Lisens", "License"),
                           tr("Dokumentasjon", "Documentation"))
                draft["owner"] = {field: input(label + tr(" [ikke oppgitt] ", " [unspecified] ")).strip()
                                  for field, label in zip(share.OWNER, prompts)}
    print(tr("Bruk bare innhold som alle mottakerne kan lese.",
             "Only use content you are willing to share with every recipient."))
    if draft["only"] or _yes(tr("Legg til godkjente spørsmål med faste svar?", "Add questions with approved answers?")):
        while True:
            question = input(tr("Spørsmål (tom linje avslutter) ", "Question (leave blank to finish) ")).strip()
            if not question:
                break
            answer = input(tr("Godkjent svar ", "Approved answer "))
            aliases = input(tr("Alternative formuleringer skilt med | [ingen] ",
                               "Alternative questions separated by | [none] "))
            draft["approved"].append(dict(question=question, answer=answer,
                                          aliases=[a.strip() for a in aliases.split("|") if a.strip()]))
    if not draft["only"]:
        source = input(tr("Lokalt dokument for søk (.md eller .txt) [ingen] ",
                          "Local document to search (.md or .txt) [none] ")).strip()
        if source:
            path = Path(source).expanduser()
            if not path.is_file() or path.suffix.lower() not in (".md", ".txt"):
                raise share.ShareInput(tr("Velg en vanlig lokal .md- eller .txt-fil.",
                                          "Choose a local .md or .txt file."))
            with path.open("rb") as handle:
                raw = handle.read(share.MAX_FAQ_BYTES + 4).removeprefix(b"\xef\xbb\xbf")
                if len(raw) > share.MAX_FAQ_BYTES:
                    raise share.ShareInput(tr("Dokumentasjonen kan være maks 16000 byte.",
                                              "The document cannot exceed 16000 bytes."))
                draft["document"] = raw.decode("utf-8")
    while True:
        query = input(tr("Prøv et spørsmål lokalt (tom linje går videre) ",
                         "Try a question locally (leave blank to continue) ")).strip()
        if not query:
            break
        try:
            result = share.preview(draft, query)
            print(result["source"], result.get("model", ""), protocol.shown(result["answer"]))
        except share.ShareInput as exc:
            print(str(exc))
    print(tr("Åpen deling tillater ukjente, 30 spørsmål per nøkkel og 200 totalt per UTC-døgn. Pokes er offentlige.",
             "Open sharing allows strangers to ask up to 30 questions per key and 200 in total per UTC day. "
             "Pokes are public."))
    draft["open"] = draft["consent"] = _yes(tr("Skal alle med den offentlige nøkkelen kunne spørre gratis?",
                                               "Allow anyone with the public key to ask for free?"))
    if not draft["open"]:
        print(tr("Be mottakeren bruke et eget hjem. Første kommando oppretter en innboks hos aamio.",
                 "Ask the recipient to use a separate home. The first command creates an inbox at aamio."))
        print("aamio --home ./min-terminal init --archive off\naamio --home ./min-terminal whoami")
        draft["key"] = input(tr("Mottakerens bekreftede offentlige key (43 tegn) ",
                                "Recipient's verified public key (43 characters) ")).strip()
        if not draft["only"] and _yes(tr("Bruk tokenkvote og signerte kvitteringer for modellen?",
                                         "Use a token quota and signed receipts for the model?")):
            draft["meter"] = True
            draft["daily"] = _number(tr("Modellspørsmål per UTC-døgn", "Model questions per UTC day"), 30, 10000)
            draft["input"] = _number(tr("Startsaldo inn", "Initial input tokens"), 100000, 100000000)
            draft["output"] = _number(tr("Startsaldo ut", "Initial output tokens"), 30000, 100000000)
    return draft


def terminal(session):
    draft = _terminal_draft()
    _, content, document, details = share.build(draft)
    print(tr("\nKontroller oppsettet før deling.\n", "\nReview the settings before sharing.\n") + protocol.shown(content))
    if document:
        print(tr("Kopi av dokument for søk:\n", "Copy of the document to search:\n") + protocol.shown(document))
    if details and not draft["open"]:
        print(tr("Modellinfo du kan dele med mottakeren:", "Model details you can share with the recipient:"), details)
    print(tr("Start oppretter en ny identitet og innboks hos aamio. Arkiv av. Køen lagres lokalt.",
             "Starting creates a new identity and an inbox at aamio. Archiving is off. The queue is stored locally."))
    confirmation = tr("Skriv DEL for å starte. Enter avbryter. ", "Type SHARE to start. Press Enter to cancel. ")
    if input(confirmation).strip() != tr("DEL", "SHARE"):
        print(tr("Avbrutt. Ingen deling startet.", "Cancelled. Sharing did not start."))
        return 0
    state = session.start(content, document)
    print(tr("Delingen kjører. Lagret oppsett:", "Sharing is active. Settings saved in"), state["config"])
    print(tr("Del bare invitasjonen under.", "Share only the invitation below."))
    if state["open"]:
        link = ask_url(state)
        if link:
            print(tr("Lenken åpner My bot uten å sende noe. Bekreft nøkkelen med meg før du sender spørsmålet.",
                     "The link opens My bot without sending anything. Verify the key with me before you send your question."))
            print(link)
        else:
            print(tr("Bruk avtalt aamio-tjeneste og tavle. Bekreft nøkkelen med meg før du spør.",
                     "Use the agreed aamio service and board. Verify the key with me before asking."))
        print(tr("Kontaktforespørselen er offentlig.", "The contact request is public."))
        print(tr("Kontaktlenke eller offentlig nøkkel:", "Contact link or public key:"), state["url"] or state["key"])
    else:
        print(tr("Kontroller nøkkelen med meg. Kjør fra mappen som har min-terminal. Siste kommando sender et spørsmål.",
                 "Verify the key with me. Run these in the folder containing min-terminal. The last command sends a question."))
        separator = "-- " if state["key"].startswith("-") else ""
        print("aamio --home ./min-terminal partner add modell " + separator + state["key"])
        print('aamio-ollama ask --home ./min-terminal modell "' + tr("Hei!", "Hello!") + '"')
    print(tr("Ctrl+C stopper delingen.", "Ctrl+C stops sharing."), flush=True)
    while session.status()["running"]:
        time.sleep(1)
    raise ShareError(tr("Arbeidsprosessen stoppet.", "The worker stopped."))


def launch(args):
    with using(getattr(args, "lang", None) or "nb"):
        return _launch(args)


def _launch(args):
    folder = Path(args.directory) if args.directory else Path.home() / ".aamio-ollama"
    session = Session(folder)
    try:
        headless = sys.platform.startswith("linux") and not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"))
        if args.terminal or (headless and not args.no_browser):
            return terminal(session)
        with _Server(session, lang=language()) as server:
            url = server.origin + "/#" + server.token
            print(tr("Privat veiviser på denne maskinen. Ikke del adressen.",
                     "Private setup on this computer. Do not share this address."), url, sep="\n", flush=True)
            if not args.no_browser:
                try:
                    opened = webbrowser.open(url)
                except (OSError, webbrowser.Error):
                    opened = False
                if not opened:
                    if sys.stdin.isatty():
                        print(tr("Fant ingen nettleser. Fortsetter her.", "No browser found. Continuing here."))
                        server.server_close()
                        return terminal(session)
                    print(tr("Uten nettleser kan du bruke aamio-ollama share --terminal",
                             "Without a browser, use aamio-ollama share --terminal --lang en"))
            print(tr("Ctrl+C stopper både delingen og veiviseren.",
                     "Ctrl+C stops both sharing and setup."), flush=True)
            server.serve_forever()
    except (KeyboardInterrupt, EOFError):
        print(tr("\nAvslutter.", "\nExiting."))
    except (share.ShareInput, ShareError) as exc:
        print(protocol.shown(str(exc)), file=sys.stderr)
        state = session.status()
        if state["config"]:
            print(state["config"], file=sys.stderr)
        return 1
    except (OSError, UnicodeError):
        print(tr("Sjekk at du har tilgang til mappen og at tekstfiler bruker UTF-8.",
                 "Check folder permissions and make sure your text files use UTF-8."), file=sys.stderr)
        return 1
    finally:
        session.close()
    return 0

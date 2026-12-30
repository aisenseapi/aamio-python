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

from . import protocol, share
from .share_session import Session, ShareError

INDEX = Path(__file__).with_name("share.html")
MAX_BODY = 128 * 1024
FIELDS = {"/models": set(), "/facts": {"model"}, "/preview": {"draft", "question"},
          "/review": {"draft"}, "/start": {"confirm"}, "/stop": set(), "/status": set()}


class _Server(ThreadingMixIn, TCPServer):
    daemon_threads = True
    request_queue_size = 4

    def __init__(self, session):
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
        self._json(405 if code == 501 else code, {"error": "Forespørselen støttes ikke."})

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
            return self._json(500, {"error": "Fant ikke share.html. Kontroller installasjonen av aamio-ollama."})
        self._send(200, page, "text/html")

    def _reject(self, status):
        if status == 413:
            self._json(status, {"error": "Forespørselen er for stor. Kort ned teksten."})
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
            return self._json(429, {"error": "En annen prøve pågår. Vent til den er ferdig."})
        try:
            status, result = 200, self._run(data)
        except (share.ShareInput, ShareError) as error:
            status, result = 400, {"error": str(error)}
        except Exception:
            status, result = 500, {"error": "Kunne ikke fullføre. Sjekk Ollama og delingsmappen."}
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
            server.review = (ticket, content, doc, time.monotonic())
            return {"config": content, "document": doc, "details": info, "ticket": ticket}
        if self.path == "/start":
            approved, server.review = server.review, None
            if not approved or approved[0] != data["confirm"] or time.monotonic() - approved[3] > 900:
                raise share.ShareInput("Se gjennom delingen på nytt før du starter.")
            return server.session.start(approved[1], approved[2])
        raise ValueError


def _yes(prompt):
    return input(prompt + " [j/N] ").strip().casefold() in ("j", "ja", "y", "yes")


def _number(prompt, default, maximum):
    while True:
        number = input(f"{prompt} [{default}] ").strip()
        if not number:
            return default
        if number.isascii() and number.isdigit() and len(number) <= 10 and 1 <= int(number) <= maximum:
            return int(number)
        print(f"Velg et heltall fra 1 til {maximum}.")


def _select(names, prompt):
    for i, name in enumerate(names, 1):
        print(f"  {i}. {name}")
    return names[_number(prompt, 1, len(names)) - 1]


def _terminal_draft():
    print("Del en modell · Ctrl+C avbryter. Ingenting deles før du skriver DEL.")
    draft = {"approved": [], "only": _yes("Bare godkjente FAQ-svar uten Ollama?")}
    if not draft["only"]:
        names = share.installed()
        if not names:
            raise share.ShareInput("Fant ingen svarmodell. Sjekk ollama list eller velg bare FAQ.")
        draft["model"] = _select(names, "Velg svarmodell")
        if len(names) > 1 and _yes("Velg automatisk en annen modell for lange spørsmål?"):
            draft["second"] = _select([n for n in names if n != draft["model"]], "Modell for lange spørsmål")
            draft["threshold"] = _number("Bytt fra og med antall tegn", share.DEFAULT_LIMIT, 4096)
        if _yes("Ta med modellinfo i svar?"):
            draft["info"] = True
            print("Lokale data for hovedmodellen:", share.facts(draft["model"]))
            if _yes("Oppgi mer om opphav og bruksvilkår?"):
                prompts = ("Utvikling", "Grunnmodell og versjon", "Utvikler", "Tilpasning og treningsdata",
                           "Andre komponenter", "Lisens", "Dokumentasjon")
                draft["owner"] = {field: input(label + " [ikke oppgitt] ").strip()
                                  for field, label in zip(share.OWNER, prompts)}
    print("Bruk bare innhold som alle mottakerne kan lese.")
    if draft["only"] or _yes("Legg til godkjente spørsmål med faste svar?"):
        while True:
            question = input("Spørsmål (tom linje avslutter) ").strip()
            if not question:
                break
            answer = input("Godkjent svar ")
            aliases = input("Alternative formuleringer skilt med | [ingen] ")
            draft["approved"].append(dict(question=question, answer=answer,
                                          aliases=[a.strip() for a in aliases.split("|") if a.strip()]))
    if not draft["only"]:
        source = input("Lokalt dokument for søk (.md eller .txt) [ingen] ").strip()
        if source:
            path = Path(source).expanduser()
            if not path.is_file() or path.suffix.lower() not in (".md", ".txt"):
                raise share.ShareInput("Velg en vanlig lokal .md- eller .txt-fil.")
            with path.open("rb") as handle:
                raw = handle.read(share.MAX_FAQ_BYTES + 4).removeprefix(b"\xef\xbb\xbf")
                if len(raw) > share.MAX_FAQ_BYTES:
                    raise share.ShareInput("Dokumentasjonen kan være maks 16000 byte.")
                draft["document"] = raw.decode("utf-8")
    while True:
        query = input("Prøv et spørsmål lokalt (tom linje går videre) ").strip()
        if not query:
            break
        try:
            result = share.preview(draft, query)
            print(result["source"], result.get("model", ""), protocol.shown(result["answer"]))
        except share.ShareInput as exc:
            print(str(exc))
    print("Åpen deling tillater ukjente, 30 spørsmål per nøkkel og 200 totalt per UTC-døgn. Pokes er offentlige.")
    draft["open"] = draft["consent"] = _yes("Skal alle med den offentlige nøkkelen kunne spørre gratis?")
    if not draft["open"]:
        print("Be mottakeren bruke et eget hjem. Første kommando oppretter en innboks hos aamio.")
        print("aamio --home ./min-terminal init --archive off\naamio --home ./min-terminal whoami")
        draft["key"] = input("Mottakerens bekreftede offentlige key (43 tegn) ").strip()
        if not draft["only"] and _yes("Bruk tokenkvote og signerte kvitteringer for modellen?"):
            draft["meter"] = True
            draft["daily"] = _number("Modellspørsmål per UTC-døgn", 30, 10000)
            draft["input"] = _number("Startsaldo inn", 100000, 100000000)
            draft["output"] = _number("Startsaldo ut", 30000, 100000000)
    return draft


def terminal(session):
    draft = _terminal_draft()
    _, content, document, details = share.build(draft)
    print("\nKontroller oppsettet før deling.\n" + protocol.shown(content))
    if document:
        print("Kopi av dokument for søk:\n" + protocol.shown(document))
    if details and not draft["open"]:
        print("Modellinfo du kan dele med mottakeren:", details)
    print("Start oppretter en ny identitet og innboks hos aamio. Arkiv av. Køen lagres lokalt.")
    if input("Skriv DEL for å starte. Enter avbryter. ").strip() != "DEL":
        print("Avbrutt. Ingen deling startet.")
        return 0
    state = session.start(content, document)
    print("Delingen kjører. Lagret oppsett:", state["config"])
    if state["open"]:
        print("Del kontaktlenke eller offentlig nøkkel:", state["url"] or state["key"])
        print("Velg My bot på https://aisense.no/try-aamio#ask-a-model når du bruker den offentlige tjenesten.")
    else:
        print("Mottakeren kontrollerer nøkkelen og kjører i samme mappe som ved opprettelsen:")
        separator = "-- " if state["key"].startswith("-") else ""
        print("aamio --home ./min-terminal partner add modell " + separator + state["key"])
        print('aamio-ollama ask --home ./min-terminal modell "Hei!"')
    print("Ctrl+C stopper delingen.", flush=True)
    while session.status()["running"]:
        time.sleep(1)
    raise ShareError("Arbeidsprosessen stoppet.")


def launch(args):
    folder = Path(args.directory) if args.directory else Path.home() / ".aamio-ollama"
    session = Session(folder)
    try:
        headless = sys.platform.startswith("linux") and not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"))
        if args.terminal or (headless and not args.no_browser):
            return terminal(session)
        with _Server(session) as server:
            url = server.origin + "/#" + server.token
            print(f"Privat veiviser på denne maskinen. Ikke del adressen.\n{url}", flush=True)
            if not args.no_browser:
                try:
                    opened = webbrowser.open(url)
                except (OSError, webbrowser.Error):
                    opened = False
                if not opened:
                    if sys.stdin.isatty():
                        print("Fant ingen nettleser. Fortsetter her.")
                        server.server_close()
                        return terminal(session)
                    print("Uten nettleser kan du bruke aamio-ollama share --terminal")
            print("Ctrl+C stopper både delingen og veiviseren.", flush=True)
            server.serve_forever()
    except (KeyboardInterrupt, EOFError):
        print("\nAvslutter.")
    except (share.ShareInput, ShareError) as exc:
        print(protocol.shown(str(exc)), file=sys.stderr)
        state = session.status()
        if state["config"]:
            print(state["config"], file=sys.stderr)
        return 1
    except (OSError, UnicodeError):
        print("Sjekk at du har tilgang til mappen og at tekstfiler bruker UTF-8.", file=sys.stderr)
        return 1
    finally:
        session.close()
    return 0

"""One explicitly started share, owned by the local wizard until it stops.

Only the trusted wizard builds the TOML. The directory and identity survive
stop, so a regular CLI run can resume them without the wizard.
"""

from contextlib import closing
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import tempfile
import threading
import tomllib

import aamio
from aamio import storage
from aamio.cli import set_archive
from aamio.client import DEFAULT_BOARD, DEFAULT_HOST
from aamio.crypto import b64url, is_key, unb64url
from aamio.runtime import Runtime

from . import client, config
from .door import board_for


START_TIMEOUT = 420
STOP_TIMEOUT = 15
CHECK = " Kjør aamio-ollama doctor --config partner.toml --probe i delingsmappen."
ERRORS = {
    "home": "Kunne ikke opprette innboksen. Sjekk tilkoblingen til aamio.",
    "index": "Kunne ikke lage søkeindeksen. Sjekk dokumentet og den lokale søkemodellen.",
    "doctor": "Oppsettet besto ikke kontrollen.",
    "worker": "Kunne ikke starte delingen. Sjekk at innboksen og lagringsmappen er tilgjengelige.",
    "timeout": "Oppstarten tok for lang tid.",
}


class ShareError(RuntimeError):
    """A message safe to show locally. Never pass subprocess text to the caller."""


def _settings(text, document):
    try:
        raw = tomllib.loads(text)
        cfg = config.parse(raw)
    except (TypeError, ValueError, RecursionError):
        raise ShareError("Oppsettet er ugyldig. Kontroller feltene og prøv igjen.") from None
    if raw.get("home") != "vert" or cfg.instances:
        raise ShareError("Delingen trenger et nytt hjem i delingsmappen.")
    if cfg.open:
        if not cfg.poke or cfg.allowed_keys:
            raise ShareError("Åpen deling krever poke og ingen faste mottakere.")
    elif (len(cfg.allowed_keys) != 1 or not cfg.allow_https
          or b64url(unb64url(cfg.allowed_keys[0])) != cfg.allowed_keys[0]):
        raise ShareError("Velg én mottaker med full offentlig nøkkel og tilgang over HTTPS.")
    if not isinstance(document, str):
        raise ShareError("Dokumentet må være tekst.")
    if cfg.knowledge or document:
        tables = list(raw.get("knowledge", {}).values())
        if (len(tables) != 1 or not cfg.active_knowledge or cfg.faq_only or not document.strip()
                or tables[0].get("sources") != ["faq.md"] or tables[0].get("database") != "knowledge.sqlite"):
            raise ShareError("Bruk ett lokalt dokument og én søkeindeks i delingsmappen.")
    host = (cfg.host or os.environ.get("AAMIO_HOST") or DEFAULT_HOST).rstrip("/")
    board, error = board_for(cfg, host)
    if not host or (cfg.open and (not board or error)):
        raise ShareError("Angi også AAMIO_BOARD når du bruker en egen aamio-tjeneste.")
    return cfg, host, board


def _write(path, text):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as file:
        file.write(text.encode("utf-8"))


def _launch(folder, host, board):
    # Use the packages already selected by this interpreter, including a source
    # checkout. Do not import code from the working directory of the share.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("AAMIO_")}
    roots = [str(Path(source).resolve().parents[1]) for source in (__file__, aamio.__file__)]
    roots.extend(part for part in env.get("PYTHONPATH", "").split(os.pathsep) if os.path.isabs(part))
    env.update(PYTHONPATH=os.pathsep.join(roots), AAMIO_HOST=host, AAMIO_HOME=str(folder / "vert"))
    if board:
        env["AAMIO_BOARD"] = board
    return subprocess.Popen(
        [sys.executable, "-P", "-B", "-u", "-X", "utf8", "-c",
         "from aamio_ollama.share_session import _child; raise SystemExit(_child())"],
        cwd=folder, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        start_new_session=os.name != "nt", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _ready(process):
    # select() cannot wait on a Windows pipe. Only one bounded line is expected.
    result = queue.Queue()

    def read():
        with process.stdout as stream:
            try:
                result.put(stream.readline(128).decode("ascii").strip())
            except (OSError, UnicodeError):
                result.put("")

    threading.Thread(target=read, daemon=True).start()
    try:
        return result.get(timeout=START_TIMEOUT)
    except queue.Empty:
        return "timeout"


def _shutdown(process):
    # EOF is the normal stop request on both Windows and POSIX, also sent by
    # the OS when the parent exits. Bound the wait for an unresponsive model.
    process.stdin.close()
    try:
        return process.wait(timeout=STOP_TIMEOUT) == 0
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)
        return False


class Session:
    def __init__(self, folder):
        self.folder = Path(folder).expanduser().absolute()
        self._lock = threading.RLock()
        self._closed = False
        self._process = None
        self._info = self._empty()

    @staticmethod
    def _empty():
        return dict(state="idle", running=False, folder="", config="", key="", url="", open=False, model="", error="")

    def status(self):
        with self._lock:
            if self._info["running"] and self._process.poll() is not None:
                self._process.stdin.close()
                self._process = None
                self._info.update(state="failed", running=False, error="Delingen stoppet uventet." + CHECK)
            return self._info.copy()

    def start(self, config_text: str, document: str = "") -> dict:
        """Create a new private directory. Wait for Worker.open, not merely Popen."""
        with self._lock:
            if self._closed:
                raise ShareError("Veiviseren er avsluttet.")
            if self.status()["state"] in ("starting", "running"):
                raise ShareError("En deling er allerede i gang. Stopp den før du starter en ny.")
            cfg, host, board = _settings(config_text, document)
            self._info = self._empty()
            self._info.update(state="starting", open=cfg.open, model=cfg.model)
            try:
                self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                folder = Path(tempfile.mkdtemp(prefix="deling-", dir=self.folder))
                path = folder / "partner.toml"
                if document:
                    _write(folder / "faq.md", document)
                _write(path, config_text)
                self._info.update(folder=str(folder), config=str(path))
                process = self._process = _launch(folder, host, board)
            except BaseException as exc:
                message = ("Kunne ikke starte arbeidsprosessen." + CHECK if self._info["config"]
                           else "Kunne ikke lagre oppsettet. Sjekk plass og skrivetilgang.")
                self.stop()
                self._info.update(state="failed", error=message)
                if not isinstance(exc, Exception):
                    raise
                raise ShareError(message) from None
        try:
            result = _ready(process)
            with self._lock:
                if self._process is not process:
                    raise ShareError("Oppstarten ble avbrutt.")
                key = result.removeprefix("ready ")
                if not result.startswith("ready ") or not is_key(key) or process.poll() is not None:
                    raise ShareError(ERRORS.get(result, ERRORS["worker"]) + CHECK)
                public = cfg.open and host == DEFAULT_HOST and board == DEFAULT_BOARD
                self._info.update(state="running", running=True, key=key, url=client.poke_url(key) if public else "")
                return self._info.copy()
        except BaseException as exc:
            with self._lock:
                if self._process is process:
                    self.stop()
                    self._info.update(state="failed", error=str(exc) if isinstance(exc, ShareError) else ERRORS["worker"] + CHECK)
            if isinstance(exc, ShareError) or not isinstance(exc, Exception):
                raise
            raise ShareError(ERRORS["worker"] + CHECK) from None

    def stop(self):
        with self._lock:
            if self._process is not None:
                try:
                    clean = _shutdown(self._process)
                except (OSError, subprocess.SubprocessError):
                    raise ShareError("Kunne ikke bekrefte at delingen stoppet. Prøv å stoppe den på nytt.") from None
                self._process = None
                self._info.update(state="stopped", running=False)
                if not clean:
                    self._info["error"] = "Delingen er stoppet. Et pågående svar kan ha blitt avbrutt."
            return self._info.copy()

    def close(self):
        with self._lock:
            self._closed = True
            self.stop()


def _serve(stop, notify):
    from . import cli, knowledge
    from .worker import Worker

    stage = "home"
    try:
        path = "partner.toml"
        cfg, error = cli._config(path)
        if stop.is_set():
            return 0
        if error or Path(cfg.home) != Path.cwd() / "vert" or os.path.lexists(cfg.home):
            raise ValueError
        with closing(Runtime(home=cfg.home, host=cfg.host, tags=[], archive=False)) as rt:
            set_archive(rt, storage.parse_policy("off"))
            if cfg.allowed_keys:
                # Before the first inbox, so even its initial allowlist is private.
                rt.partner_add("kunde", cfg.allowed_keys[0])
            if stop.is_set():
                return 0
            rt.ensure_inbox()
            rt.save_state()
        stage = "index"
        for item in cfg.active_knowledge:
            if stop.is_set() or not knowledge.sync(item, stop=stop).get("ready"):
                raise ValueError
        stage = "doctor"
        if stop.is_set() or cli.doctor(path, probe=True):
            raise ValueError
        stage = "worker"
        if stop.is_set():
            return 0
        with Worker(cfg) as worker:
            if stop.is_set():
                return 0
            if cfg.open and not worker.jobs.doors():
                raise ValueError
            notify("ready " + worker.rt.keys.public)
            stage = None
            worker.run(stop)
        return 0
    except Exception:
        if stage:
            notify(stage)
        return 1


def _child():
    # The only stdout protocol is a public key or a fixed failure code.
    channel, sys.stdout = sys.stdout, sys.stderr
    stop = threading.Event()

    def watch_parent():
        try:
            os.read(0, 1)
        finally:
            stop.set()

    threading.Thread(target=watch_parent, daemon=True).start()
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: stop.set())
    return _serve(stop, lambda value: print(value, file=channel, flush=True))

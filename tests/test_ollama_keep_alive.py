"""The operator controls model residency for this invocation. No service beyond the loopback stand-in."""

from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio.runtime import Runtime
from aamio_ollama import cli
from aamio_ollama.config import load
from ollama_fake import FakeOllama


@pytest.fixture
def fake():
    server = FakeOllama(answer="Ready.")
    try:
        yield server
    finally:
        server.close()


@pytest.mark.parametrize("command", ["run", "doctor"])
@pytest.mark.parametrize("in_file, override, expected", [
    (None, None, -1),
    ("0", None, 0),
    ('"30m"', None, "30m"),
    ('"30m"', "-1", -1),
    ("-1", "0", 0),
    ("0", "90", 90),
    (None, "30m", "30m"),
    ("60", "1h30m", "1h30m"),
])
def test_keep_alive_reaches_the_chat_request_without_editing_the_file(
        command, in_file, override, expected, fake, tmp_path, monkeypatch):
    path = tmp_path / "partner.toml"
    settings = ('home = "partner"\nmodel = "test:1b"\nollama_port = %d\n'
                'open = true\nhost = "http://127.0.0.1:9"\n' % fake.port)
    if in_file is not None:
        settings += "keep_alive = %s\n" % in_file
    original = settings.encode("utf-8")
    path.write_bytes(original)
    args = [command, "--config", str(path)]
    if command == "doctor":
        config = load(path)
        Runtime(home=config.home, host=config.host, archive=False).close()
        args.append("--probe")
    else:
        # Exercise the real worker's model call once, without starting a listener or changing signal handlers.
        def open_once(worker):
            worker.rt = SimpleNamespace(keys=SimpleNamespace(public="A" * 43), close=lambda: None)
            return worker

        monkeypatch.setattr(cli.signal, "signal", lambda *args: None)
        monkeypatch.setattr(cli.Worker, "open", open_once)
        monkeypatch.setattr(cli.Worker, "run", lambda worker, stop: worker._ask_model("Ready?"))
    if override is not None:
        args.extend(["--keep-alive", override])
    assert cli.main(args) == 0
    (request,) = fake.calls
    assert request["keep_alive"] == expected
    assert type(request["keep_alive"]) is type(expected)
    assert path.read_bytes() == original


@pytest.mark.parametrize("command", ["run", "doctor"])
@pytest.mark.parametrize("value", ["-2", "", "forever", "30minutes", "1h30m?"])
def test_invalid_keep_alive_stops_during_argument_parsing(command, value, monkeypatch, capsys):
    monkeypatch.setattr(cli, command, lambda *a, **kw: pytest.fail("started with an invalid duration"))
    with pytest.raises(SystemExit) as error:
        cli.main([command, "--config", "partner.toml", "--keep-alive", value])
    assert error.value.code == 2
    assert "--keep-alive" in capsys.readouterr().err


def test_ask_cannot_choose_how_long_the_partner_keeps_a_model_loaded(monkeypatch, capsys):
    monkeypatch.setattr(cli, "ask", lambda *a, **kw: pytest.fail("started sending"))
    with pytest.raises(SystemExit) as error:
        cli.main(["ask", "partner", "Ready?", "--keep-alive", "0"])
    assert error.value.code == 2
    assert "--keep-alive" in capsys.readouterr().err

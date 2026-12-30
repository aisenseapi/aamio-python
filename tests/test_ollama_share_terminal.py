"""Run the real terminal prompts and TOML builder without a browser, socket, model or worker."""

from pathlib import Path
import sys
import tomllib
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "programs/ollama/src")]

from aamio.crypto import Keys
from aamio_ollama import cli, config, faq, model, share, share_ui

PEER = Keys(bytes(range(32))).public
BOT = Keys(bytes(range(1, 33))).public
FAQ = ["ja", "Når åpner dere?", "Klokken ti.", "Åpningstid? | Når åpner butikken?", ""]


@pytest.fixture
def wizard(tmp_path, monkeypatch):
    session = Mock(spec=share_ui.Session)
    factory = Mock(return_value=session)
    monkeypatch.setattr(share_ui, "Session", factory)
    session.status.return_value = {"running": False, "config": ""}
    monkeypatch.setattr(share_ui, "time", SimpleNamespace(sleep=Mock(side_effect=KeyboardInterrupt)))
    monkeypatch.setattr(share_ui, "_Server", Mock(side_effect=AssertionError("Unexpected HTTP server")))
    monkeypatch.setattr(share_ui.webbrowser, "open", Mock(side_effect=AssertionError("Unexpected browser")))
    monkeypatch.setattr(model, "_call", Mock(side_effect=AssertionError("Unexpected Ollama request")))
    monkeypatch.setattr(share, "installed", Mock(return_value=["small:1b"]))
    monkeypatch.setattr(share, "facts", Mock(side_effect=lambda name, **kw: {"model": name}))
    folder = tmp_path / "Deling med mellomrom"

    def run(answers, *args):
        prompts = Mock(side_effect=answers)
        monkeypatch.setattr("builtins.input", prompts)

        def start(text, document):
            assert "DEL" in prompts.call_args.args[0] and prompts.call_count == len(answers)
            cfg = config.parse(tomllib.loads(text), str(folder / "partner.toml"))
            session.status.return_value = dict(running=True, config=str(folder / "partner.toml"),
                                               key=BOT, url="https://example.org/ask/bot", open=cfg.open)
            return session.status.return_value

        session.start.side_effect = start
        code = cli.main(["share", "--directory", str(folder), *args])
        factory.assert_called_once_with(folder)
        session.close.assert_called_once_with()
        return code

    return run, session


@pytest.mark.parametrize("end", ["", "nei", "del", "ja", EOFError, KeyboardInterrupt])
def test_a_public_review_without_explicit_del_never_starts(wizard, end, capsys):
    run, session = wizard
    assert run([*FAQ, "", "j", end], "--terminal") == 0
    assert "open = true" in capsys.readouterr().out
    session.start.assert_not_called()


def test_eof_before_any_settings_cancels_on_headless_linux(wizard, monkeypatch):
    run, session = wizard
    monkeypatch.setattr(share_ui, "sys", SimpleNamespace(platform="linux", stderr=sys.stderr))
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert run([EOFError]) == 0
    session.start.assert_not_called()
    share.installed.assert_not_called()


def test_private_setup_with_an_invalid_recipient_cannot_start_or_turn_public(wizard):
    run, session = wizard
    assert run([*FAQ, "", "n", "invalid-key"], "--terminal") == 1
    session.start.assert_not_called()


def test_no_installed_chat_model_does_not_silently_switch_to_another_mode(wizard):
    run, session = wizard
    share.installed.return_value = []
    assert run(["n"], "--terminal") == 1
    session.start.assert_not_called()


def test_faq_only_previews_alias_and_miss_before_explicit_public_start(wizard, capsys):
    run, session = wizard
    assert run([*FAQ, "ÅPNINGSTID?", "Andre dager?", "", "ja", "DEL"], "--terminal") == 0
    session.start.assert_called_once()
    text, document = session.start.call_args.args
    cfg = config.parse(tomllib.loads(text))
    assert cfg.faq_only and cfg.open and cfg.poke and not cfg.allowed_keys and not document
    assert cfg.faq[0].aliases == ("Åpningstid?", "Når åpner butikken?")
    output = capsys.readouterr().out
    assert output.index("Klokken ti.") < output.index(faq.MISSING) < output.index("open = true")
    assert "https://example.org/ask/bot" in output
    share.installed.assert_not_called()
    share.facts.assert_not_called()
    model._call.assert_not_called()


def test_private_auto_selection_previews_both_models_and_reviews_the_actual_balance(wizard, monkeypatch, capsys):
    run, session = wizard
    share.installed.return_value = ["small:1b", "large:8b"]
    monkeypatch.setattr(model, "where", Mock(return_value=None))
    chat = Mock(return_value="Svar.")
    monkeypatch.setattr(model, "chat", chat)
    # Invalid model index, threshold and daily limit are asked for again.
    choices = ["n", "3", "1", "ja", "1", "0", "5", "n", "n", ""]
    trials = ["fire", "12345", ""]
    private = ["n", PEER, "ja", "-1", "7", "1000", "300", "DEL"]
    assert run(choices + trials + private, "--terminal") == 0
    assert [(c.args[1], c.args[3]) for c in chat.call_args_list] == [("small:1b", "fire"), ("large:8b", "12345")]
    session.start.assert_called_once()
    text, document = session.start.call_args.args
    cfg = config.parse(tomllib.loads(text))
    assert not document and not cfg.open and not cfg.poke and cfg.allowed_keys == (PEER,) and cfg.allow_https
    assert cfg.router.enabled and cfg.router.long_question_chars == 5
    assert cfg.metering and cfg.receipts
    customer, = cfg.customers
    assert customer.key == PEER and customer.models == ("small:1b", "large:8b")
    assert (customer.daily_questions, customer.input_tokens, customer.output_tokens) == (7, 1000, 300)
    output = capsys.readouterr().out
    assert text in output and "partner add modell " + BOT in output and "https://example.org" not in output


@pytest.mark.parametrize("extra", [0, 1])
def test_document_with_utf8_bom_is_complete_or_refused_before_sharing(wizard, tmp_path, extra, capsys):
    run, session = wizard
    document = "x" * (share.MAX_FAQ_BYTES + extra)
    source = tmp_path / "guide.md"
    source.write_text(document, encoding="utf-8-sig")
    code = run(["n", "1", "n", "n", str(source), "", "j", "DEL"], "--terminal")
    capsys.readouterr()
    if extra:
        assert code == 1
        session.start.assert_not_called()
    else:
        assert code == 0
        session.start.assert_called_once()
        assert session.start.call_args.args[1] == document


def test_no_browser_prints_the_local_url_and_never_prompts_or_starts(wizard, monkeypatch, capsys):
    run, session = wizard
    server = MagicMock()
    server.__enter__.return_value = server
    server.origin, server.token = "http://127.0.0.1:11400", "local-ticket"
    monkeypatch.setattr(share_ui, "_Server", Mock(return_value=server))
    monkeypatch.setattr(share_ui, "sys", SimpleNamespace(platform="linux", stderr=sys.stderr))
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert run([], "--no-browser") == 0
    assert server.origin + "/#" + server.token in capsys.readouterr().out
    server.serve_forever.assert_called_once_with()
    session.start.assert_not_called()


def test_config_runs_the_existing_file_without_starting_a_new_wizard(tmp_path, monkeypatch):
    path = tmp_path / "Min mappe" / "partner.toml"
    path.parent.mkdir()
    path.write_text('home = "existing"\nmodel = "small:1b"\n', encoding="utf-8")
    run = Mock(return_value=7)
    monkeypatch.setattr(cli, "run", run)
    monkeypatch.setattr(share_ui, "launch", Mock(side_effect=AssertionError("Unexpected setup")))
    assert cli.main(["share", "--config", str(path)]) == 7
    run.assert_called_once_with(str(path))
    for flags in (["--terminal"], ["--no-browser"], ["--directory", str(tmp_path)]):
        with pytest.raises(SystemExit) as exc:
            cli.main(["share", "--config", str(path), *flags])
        assert exc.value.code == 2
    run.assert_called_once()

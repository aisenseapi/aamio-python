"""Run the real terminal prompts and TOML builder without a browser, socket, model or worker."""

import builtins
from pathlib import Path
import sys
import tomllib
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "programs/ollama/src")]

from aamio.crypto import Keys, hash_prefix
from aamio_ollama import cli, client, config, faq, model, share, share_ui

PEER = Keys(bytes(range(32))).public
BOT = Keys(bytes(range(1, 33))).public
FAQ = ["ja", "Når åpner dere?", "Klokken ti.", "Åpningstid? | Når åpner butikken?", ""]
EN_FAQ = ["yes", "What time do you open?", "At ten.", "Hours? | When do you open?", ""]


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

    def run(answers, *args, bot=BOT, url="https://example.org/ask/bot"):
        prompts = Mock(side_effect=answers)
        monkeypatch.setattr("builtins.input", prompts)

        def start(text, document):
            confirm = "SHARE" if "en" in args else "DEL"
            assert confirm in prompts.call_args.args[0] and prompts.call_count == len(answers)
            cfg = config.parse(tomllib.loads(text), str(folder / "partner.toml"))
            session.status.return_value = dict(state="running", running=True, config=str(folder / "partner.toml"),
                                               key=bot, url=url, open=cfg.open)
            return session.status.return_value

        session.start.side_effect = start
        code = cli.main(["share", "--directory", str(folder), *args])
        factory.assert_called_once_with(folder)
        session.close.assert_called_once_with()
        return code

    return run, session


@pytest.mark.parametrize("end", ["", "nei", "del", "ja", "SHARE", EOFError, KeyboardInterrupt])
def test_a_public_review_without_explicit_del_never_starts(wizard, end, capsys):
    run, session = wizard
    assert run([*FAQ, "", "j", end], "--terminal") == 0
    assert "open = true" in capsys.readouterr().out
    session.start.assert_not_called()


@pytest.mark.parametrize("end", ["", "yes", "share", "SHARE now", "DEL", EOFError, KeyboardInterrupt])
def test_english_public_review_requires_explicit_share(wizard, end, capsys):
    run, session = wizard
    assert run([*EN_FAQ, "", "y", end], "--terminal", "--lang", "en") == 0
    out = capsys.readouterr().out
    assert "open = true" in out and "Archiving is off" in out
    assert "My bot" not in out and "https://" not in out
    session.start.assert_not_called()


@pytest.mark.parametrize("lang,confirm", [("en", "SHARE"), ("nb", "DEL")])
def test_public_invitation_and_local_faq_preview_match_explicit_language(wizard, capsys, lang, confirm):
    run, session = wizard
    args = [*EN_FAQ, "HOURS?", "On Sundays?", "", " YES ", confirm]
    assert run(args, "--terminal", "--lang", lang, url=client.poke_url(BOT)) == 0
    text, document = session.start.call_args.args
    cfg = config.parse(tomllib.loads(text))
    assert not document and cfg.open and cfg.poke and cfg.faq_only and cfg.faq_language == lang
    out = capsys.readouterr().out
    missing = faq.MISSING_EN if lang == "en" else faq.MISSING
    assert out.index("At ten.") < out.index(missing) < out.index("open = true")
    direct = f"https://aisense.no/try-aamio#ask-a-model&to={hash_prefix(BOT)}&key={BOT}"
    assert direct in out.splitlines() and client.poke_url(BOT) in out
    if lang == "en":
        assert builtins.input.call_args_list[0].args[0].endswith("without Ollama? [y/N] ")
        assert "Pokes are public" in out and "Verify the key" in out and "without sending" in out
        assert "30 questions per key" in out and "200 in total" in out
        assert faq.MISSING not in out and "Delingen kjører" not in out
    else:
        assert builtins.input.call_args_list[0].args[0].endswith("uten Ollama? [j/N] ")
        assert "Pokes er offentlige" in out and "Bekreft nøkkelen" in out and "uten å sende" in out
        assert faq.MISSING_EN not in out
    share.installed.assert_not_called()
    model._call.assert_not_called()
    share_ui.webbrowser.open.assert_not_called()


def test_open_invitation_on_custom_service_does_not_send_users_to_try(wizard, capsys):
    run, session = wizard
    assert run([*EN_FAQ, "", "yes", "SHARE"], "--terminal", "--lang", "en", url="") == 0
    out = capsys.readouterr().out
    assert BOT in out and "agreed aamio service" in out and "https://" not in out
    session.start.assert_called_once()


def test_english_private_invitation_keeps_the_recipient_home_and_handles_a_leading_dash(wizard, capsys):
    run, session = wizard
    bot = "-" + BOT[1:]
    assert run([*EN_FAQ, "", "", PEER, "SHARE"], "--terminal", "--lang", "en", bot=bot,
               url=client.poke_url(bot)) == 0
    cfg = config.parse(tomllib.loads(session.start.call_args.args[0]))
    assert not cfg.open and cfg.allowed_keys == (PEER,)
    out = capsys.readouterr().out
    assert "https://" not in out and "Verify the key" in out
    assert "aamio --home ./min-terminal partner add modell -- " + bot in out
    assert 'aamio-ollama ask --home ./min-terminal modell "Hello!"' in out


def test_english_private_model_prompts_disclosure_search_and_metering(wizard, capsys, tmp_path):
    run, session = wizard
    share.installed.return_value = ["small:1b", "large:8b"]
    path = tmp_path / "knowledge.md"
    path.write_text("Åpent på søndag.", encoding="utf-8")
    models = ["n", "0", "2", "y", "1", "123", "yes", "y"]
    metadata = ["", "", "Åse", "", "", "MIT", ""]
    private = ["n", PEER, "yes", "6", "1000", "200", "SHARE"]
    assert run([*models, *metadata, "no", str(path), "", *private], "--terminal", "--lang", "en") == 0
    text, document = session.start.call_args.args
    cfg = config.parse(tomllib.loads(text))
    assert cfg.model_info and cfg.metering and cfg.receipts and cfg.router.long_question_chars == 123
    assert cfg.customers[0].daily_questions == 6 and not cfg.open and cfg.allowed_keys == (PEER,)
    assert document == "Åpent på søndag."
    prompts = "\n".join(call.args[0] for call in builtins.input.call_args_list)
    for label in ("Choose a chat model", "Model for long questions", "Base model and version", "License",
                  "Local document to search", "verified public key", "signed receipts", "Initial output tokens"):
        assert label in prompts
    out = capsys.readouterr().out
    assert "Enter a whole number from 1 to 2" in out and "Local details" in out
    assert "Åse" in out and "MIT" in out and document in out
    assert "Velg et heltall" not in out


def test_english_terminal_reports_missing_models_in_english(wizard, capsys):
    run, session = wizard
    share.installed.return_value = []
    assert run(["no"], "--terminal", "--lang", "en") == 1
    assert "No chat model found" in capsys.readouterr().err
    session.start.assert_not_called()


def test_eof_before_any_settings_cancels_on_headless_linux(wizard, monkeypatch):
    run, session = wizard
    monkeypatch.setattr(share_ui, "sys", SimpleNamespace(platform="linux", stderr=sys.stderr))
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert run([EOFError]) == 0
    session.start.assert_not_called()
    share.installed.assert_not_called()


def test_headless_setup_preserves_english_on_eof_and_resets_it_for_the_next_run(wizard, monkeypatch, capsys):
    run, session = wizard
    monkeypatch.setattr(share_ui, "sys", SimpleNamespace(platform="linux", stderr=sys.stderr))
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert run([EOFError], "--lang", "en") == 0
    out = capsys.readouterr().out
    assert "until you type SHARE" in out and "Exiting." in out
    assert share_ui.language() == "nb"
    session.start.assert_not_called()


def test_invalid_language_fails_before_any_setup(monkeypatch):
    launch = Mock(side_effect=AssertionError("Unexpected setup"))
    monkeypatch.setattr(share_ui, "launch", launch)
    with pytest.raises(SystemExit) as exc:
        cli.main(["share", "--lang", "de", "--terminal"])
    assert exc.value.code == 2
    launch.assert_not_called()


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
    out = capsys.readouterr().out
    assert server.origin + "/#" + server.token in out and "Ikke del adressen." in out
    builtins.input.assert_not_called()
    server.serve_forever.assert_called_once_with()
    session.start.assert_not_called()


def test_browser_unavailable_keeps_english_during_terminal_fallback(wizard, monkeypatch, capsys):
    run, session = wizard
    server = MagicMock()
    server.__enter__.return_value = server
    server.origin, server.token = "http://127.0.0.1:11400", "private-ticket"
    monkeypatch.setattr(share_ui, "_Server", Mock(return_value=server))
    monkeypatch.setattr(share_ui, "sys", SimpleNamespace(platform="win32", stderr=sys.stderr,
                                                        stdin=SimpleNamespace(isatty=lambda: True)))
    monkeypatch.setattr(share_ui.webbrowser, "open", Mock(return_value=False))
    assert run([*EN_FAQ, "", "yes", "DEL"], "--lang", "en") == 0
    out = capsys.readouterr().out
    assert "Do not share this address." in out and "No browser found" in out
    assert "until you type SHARE" in out and "Sharing did not start" in out
    server.server_close.assert_called_once()
    server.serve_forever.assert_not_called()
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
    for flags in (["--terminal"], ["--no-browser"], ["--directory", str(tmp_path)],
                  ["--lang", "en"], ["--lang", "nb"]):
        with pytest.raises(SystemExit) as exc:
            cli.main(["share", "--config", str(path), *flags])
        assert exc.value.code == 2
    run.assert_called_once()

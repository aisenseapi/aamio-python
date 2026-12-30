"""The operator can inspect or credit a fixed partner locally and the asker can keep a verified receipt."""

import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "programs" / "ollama" / "src")]

from aamio.crypto import Keys
from aamio_ollama import cli, protocol, receipt
from aamio_ollama.config import MAX_TOKENS

PARTNER = Keys(bytes([4]) * 32)
ASKER = Keys(bytes([5]) * 32)


@pytest.fixture
def path(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Metering administration must not open the runtime or contact a model")

    monkeypatch.setattr(cli, "Runtime", forbidden)
    monkeypatch.setattr(cli.model, "_call", forbidden)
    path = tmp_path / "partner.toml"
    path.write_text(f"""
home = "home"
model = "small"
allowed_keys = ["{ASKER.public}"]

[metering]
enabled = true
receipts = true

[[customers]]
name = "Lab"
key = "{ASKER.public}"
output_tokens = 300
""", encoding="utf-8")
    return path


def command(path, action, *args):
    return cli.main([action, "--config", str(path), *args])


@pytest.mark.parametrize("action", ["balance", "usage"])
def test_empty_credit_is_visible_in_plain_text_and_json(path, action, capsys):
    path.write_text(path.read_text(encoding="utf-8").replace("output_tokens = 300", "output_tokens = 0"), encoding="utf-8")
    assert command(path, action) == 0
    text = capsys.readouterr().out
    assert "blocked" in text and "output" in text and "credit" in text
    assert command(path, action, "--json") == 0
    item, = json.loads(capsys.readouterr().out)["customers"]
    assert item["blocked"] and item["blocked_reason"] == "output_exhausted"
    assert not (path.parent / "home").exists()


@pytest.mark.parametrize("action", ["usage", "balance", "credit"])
def test_each_command_has_help(action, capsys):
    with pytest.raises(SystemExit) as done:
        cli.main([action, "--help"])
    assert done.value.code == 0
    help_text = capsys.readouterr().out
    for option in ["--config", "--json"] + (["--id", "--input", "--output"] if action == "credit" else ["--partner"]):
        assert option in help_text


@pytest.mark.parametrize("action", ["balance", "usage", "credit"])
def test_public_key_starting_with_dash_is_a_partner(path, action, capsys):
    key = Keys(bytes([41]) * 32).public
    assert key.startswith("-")
    path.write_text(path.read_text(encoding="utf-8").replace(ASKER.public, key), encoding="utf-8")
    args = [key, "--output", "1", "--id", "top-up"] if action == "credit" else ["--partner", key]
    assert command(path, action, *args, "--json") == 0
    item, = json.loads(capsys.readouterr().out)["customers"]
    assert item["output_remaining"] == (301 if action == "credit" else 300)


def test_poke_with_dash_at_start_of_key(monkeypatch):
    key = Keys(bytes([41]) * 32).public
    monkeypatch.setattr(cli, "ask", lambda args: (args.poke, args.partner, args.question))
    assert cli.main(["ask", "--poke", key, "Test"]) == (True, key, "Test")
    with pytest.raises(SystemExit) as bad:
        cli.main(["ask", "--poke", "--unknown", "Test"])
    assert bad.value.code == 2


def test_cli_credit_once_and_inspect_the_same_balance(path, capsys):
    args = ("Lab", "--output", "200", "--id", "shop:order-1")
    assert command(path, "credit", *args, "--json") == 0
    report = json.loads(capsys.readouterr().out)
    assert report["applied"] is True and report["customers"][0]["output_remaining"] == 500
    assert command(path, "credit", *args) == 0
    assert "already recorded" in capsys.readouterr().out
    assert command(path, "credit", "Lab", "--output", "201", "--id", "shop:order-1") != 0
    assert not capsys.readouterr().out
    assert command(path, "balance", "--partner", ASKER.public, "--json") == 0
    item, = json.loads(capsys.readouterr().out)["customers"]
    assert item["input_remaining"] is None and item["output_remaining"] == 500
    assert command(path, "balance") == 0
    assert "Lab: unlimited input tokens and 500 output tokens remaining" in capsys.readouterr().out
    assert command(path, "usage", "--partner", "Lab") == 0
    assert "Lab: 0 answers, 0 input tokens and 0 output tokens used" in capsys.readouterr().out
    assert command(path, "usage", "--partner", "Missing") != 0
    assert not capsys.readouterr().out


def test_inspecting_unused_or_unlimited_accounts_does_not_create_a_ledger(path, capsys):
    path.write_text(path.read_text(encoding="utf-8").replace("output_tokens = 300", "daily_questions = 20"),
                    encoding="utf-8")
    assert command(path, "usage", "--partner", ASKER.public) == 0
    assert "0 of 20 questions" in capsys.readouterr().out
    assert command(path, "balance", "--json") == 0
    row, = json.loads(capsys.readouterr().out)["customers"]
    assert row["daily_questions"] == 20 and row["today"] == 0
    assert row["input_remaining"] is None and row["output_remaining"] is None
    assert not (path.parent / "home").exists()


def test_disabled_rule_cannot_silently_reset_a_balance(path, capsys):
    assert command(path, "credit", "Lab", "--output", "4", "--id", "one") == 0
    capsys.readouterr()
    original = path.read_text(encoding="utf-8")
    path.write_text(original.replace("output_tokens = 300", ""), encoding="utf-8")
    assert command(path, "doctor") == 1
    assert "Initial token limits" in capsys.readouterr().out
    assert command(path, "balance") == 1
    assert "Initial token limits" in capsys.readouterr().err
    path.write_text(original, encoding="utf-8")
    assert command(path, "balance", "--json") == 0
    assert json.loads(capsys.readouterr().out)["customers"][0]["output_remaining"] == 304


def test_no_partial_credit_if_an_account_is_unlimited_or_would_overflow(path, capsys):
    for args in (["--input", "1", "--output", "9"], ["--output", str(MAX_TOKENS)]):
        assert command(path, "credit", "Lab", "--id", "one", *args) != 0
    assert not capsys.readouterr().out
    assert command(path, "balance", "--json") == 0
    assert json.loads(capsys.readouterr().out)["customers"][0]["output_remaining"] == 300
    assert command(path, "credit", ASKER.public, "--id", "one", "--output", "9", "--json") == 0
    assert json.loads(capsys.readouterr().out)["customers"][0]["output_remaining"] == 309


@pytest.mark.parametrize("args", [
    ["--output", "500"], ["--id", "ok", "--input", "-1"], ["--id", "ok", "--output", "1.5"],
    ["--id", "ok", "--output", str(MAX_TOKENS + 1)], ["--id", "ok", "--output", "2_000"],
    ["--id", "ok", "--ou", "11"],
])
def test_bad_credit_command_does_not_open_a_database(path, args):
    with pytest.raises(SystemExit) as failed:
        command(path, "credit", "Lab", *args)
    assert failed.value.code == 2 and not (path.parent / "home").exists()


@pytest.mark.parametrize("args", [
    ["--id", "ok"], ["--id", "ok", "--output", "0"], ["--id", "", "--output", "1"],
    ["--id", "two words", "--input", "1"], ["--id", "z" * 129, "--output", "1"],
])
def test_malformed_credit_or_empty_amount_fails_before_admin(path, args):
    assert command(path, "credit", "Lab", *args) == 2
    assert not (path.parent / "home").exists()


def test_bad_config_and_disabled_mode_leave_home_untouched(path, capsys):
    path.write_text('home = "home"\nmodel = "x"\n', encoding="utf-8")
    assert command(path, "balance") == 2
    assert "Metering is off" in capsys.readouterr().err
    path.write_text("home =", encoding="utf-8")
    assert command(path, "usage", "--json") == 2
    assert "configuration" in capsys.readouterr().err
    assert not (path.parent / "home").exists()


def test_failed_credit_warns_about_retry_and_does_not_echo_local_data(path, monkeypatch, capsys):
    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("mock database details")

    monkeypatch.setattr("aamio_ollama.ledger.admin", broken)
    assert command(path, "credit", "Lab", "--output", "9", "--id", "one", "--json") == 1
    output = capsys.readouterr()
    assert not output.out and "same --id" in output.err and "database details" not in output.err


def test_doctor_warns_when_a_listed_key_has_no_customer_rule(path, monkeypatch, capsys):
    config = path.read_text(encoding="utf-8")
    path.write_text(config.replace("allowed_keys = [", f'allowed_keys = ["{PARTNER.public}", '), encoding="utf-8")
    monkeypatch.setattr(cli.model, "installed", lambda port: ["small"])
    monkeypatch.setattr(cli.model, "where", lambda *args, **kwargs: None)
    assert command(path, "doctor") == 1  # no identity in this home yet
    assert "1 allowed key(s) have no customer rule" in capsys.readouterr().out


def test_doctor_distinguishes_metering_and_open_access(path, monkeypatch, capsys):
    path.write_text("open = true\n" + path.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(cli.model, "installed", lambda port: ["small"])
    monkeypatch.setattr(cli.model, "where", lambda *args, **kwargs: None)
    assert command(path, "doctor") == 1  # no identity in this home yet
    text = capsys.readouterr().out
    assert "metering for 1 fixed partner" in text and "receipts on" in text and "separate daily" in text
    assert not (path.parent / "home").exists()


def test_cli_retains_signed_receipt_in_json_only_and_refuses_a_forged_count(monkeypatch, capsys):
    question = "What is 14 plus 19?"
    request = "b" * 32
    usage = {"model": "small", "input_tokens": 14, "output_tokens": 2, "input_remaining": None,
             "output_remaining": 498, "at": 1798502400}
    proof = receipt.issue(PARTNER, ASKER.public, request, protocol.question_sha(question), usage)
    data = protocol.reply_data(request)
    data["ollama"]["receipt"] = proof
    message = {"verified": True, "from_key": PARTNER.public, "body": {"data": data, "text": "33", "re": "a" * 64}}
    runtime = SimpleNamespace(keys=ASKER, partner_by_name=lambda name: {"name": name, "key": PARTNER.public},
                              send=lambda *args, **kwargs: {"sha256": "a" * 64},
                              read=lambda **kwargs: [message], close=lambda: None)
    monkeypatch.setattr(cli, "Runtime", lambda **kwargs: runtime)
    args = ["ask", "model", question, "--id", request, "--wait", "1"]
    assert cli.main(args) == 0
    assert capsys.readouterr().out.strip() == "33"
    assert cli.main([*args, "--json"]) == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["text"] == "33" and answer["receipt"] == proof
    proof["output_tokens"] = 3
    assert cli.main([*args, "--json"]) == 2
    failed = capsys.readouterr()
    assert not failed.out and "receipt" in failed.err

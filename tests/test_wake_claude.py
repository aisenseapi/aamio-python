"""A wake can start only the configured restricted worker, once per queue claim."""

import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import uuid

import pytest

from aamio.wake_claude import ClaudeCodeAdapter, ClaudeWakeError, SYSTEM_PROMPT, session_id_for


def request(**changes):
    values = {"wake_id": "wake-test-1", "target": "claude", "post_ids": ("post-1",),
              "context": {"pokes": [{"id": "post-1", "sender_prefix": "12345678"}]}}
    values.update(changes)
    return SimpleNamespace(**values)


def adapter(tmp_path, **options):
    return ClaudeCodeAdapter(str(Path(sys.executable).resolve()), str(tmp_path), **options)


def successful_receipt(wake_id="wake-test-1"):
    return {"type": "result", "subtype": "success", "is_error": False,
            "session_id": session_id_for(wake_id), "result": "Inspect the contact request.",
            "modelUsage": {"configured-test-model": {"inputTokens": 10}}}


def fake_worker(monkeypatch, result=None, exitcode=0, error=None):
    calls = []

    def start(args, **kwargs):
        call = {"args": args, **kwargs}
        calls.append(call)
        if isinstance(error, OSError):
            raise error

        def communicate(payload, timeout):
            call.update(payload=payload, timeout=timeout)
            if error:
                raise error
            raw = json.dumps(successful_receipt() if result is None else result).encode()
            kwargs["stdout"].write(raw)
            return None, None

        return SimpleNamespace(communicate=communicate, returncode=exitcode, pid=123456)

    monkeypatch.setattr("aamio.wake_claude.subprocess.Popen", start)
    return calls


def test_result_is_from_this_stable_session(tmp_path, monkeypatch):
    calls = fake_worker(monkeypatch)
    actual = adapter(tmp_path).perform(request())
    assert actual == {"output": "Inspect the contact request.", "session_id": session_id_for("wake-test-1"),
                      "model": "configured-test-model"}
    assert len(calls) == 1
    assert str(uuid.UUID(actual["session_id"])) == actual["session_id"]
    assert session_id_for("wake-test-2") != actual["session_id"]


def test_sender_content_cannot_choose_command_or_permissions(tmp_path, monkeypatch):
    calls = fake_worker(monkeypatch)
    text = '"; powershell Remove-Item *; --resume existing --dangerously-skip-permissions'
    adapter(tmp_path, model="owner-model").perform(request(target=text, context={"pokes": [{"text": text}]}))
    call = calls[0]
    args = call["args"]
    assert args[0] == str(Path(sys.executable).resolve())
    assert call["cwd"] == str(tmp_path)
    assert call["shell"] is False
    assert "--resume" not in args and "--dangerously-skip-permissions" not in args
    assert text not in args
    assert args[args.index("--model") + 1] == "owner-model"
    assert args[args.index("--system-prompt") + 1] == SYSTEM_PROMPT
    assert json.loads(call["payload"])["context"]["pokes"][0]["text"] == text


def test_no_inherited_tools_servers_or_hooks(tmp_path, monkeypatch):
    calls = fake_worker(monkeypatch)
    adapter(tmp_path).perform(request())
    args = calls[0]["args"]
    assert "--restricted" in args and "--strict-mcp-config" in args
    assert "--disable-slash-commands" in args
    assert args[args.index("--tools") + 1] == ""
    assert args[args.index("--setting-sources") + 1] == ""
    assert args[args.index("--permission-mode") + 1] == "dontAsk"
    assert json.loads(args[args.index("--settings") + 1])["disableAllHooks"] is True
    assert json.loads(args[args.index("--mcp-config") + 1]) == {"mcpServers": {}}
    assert "--allowedTools" not in args


def test_bridge_grants_only_poke_show_and_keeps_token_out_of_arguments(tmp_path, monkeypatch):
    calls = fake_worker(monkeypatch)
    bridge = {"mcpServers": {"aamio_wake": {"command": sys.executable, "args": ["-m", "aamio.wake_bridge"]}}}
    adapter(tmp_path, bridge=bridge, bridge_env={"AAMIO_WAKE_TOKEN": "test-secret"}).perform(request())
    args = calls[0]["args"]
    assert args[args.index("--allowedTools") + 1] == "mcp__aamio_wake__poke_show"
    assert "test-secret" not in json.dumps(args)
    assert calls[0]["env"]["AAMIO_WAKE_TOKEN"] == "test-secret"
    assert json.loads(args[args.index("--mcp-config") + 1]) == bridge


@pytest.mark.parametrize("bad", [
    {"mcpServers": {"other": {"command": "unexpected"}}},
    {"mcpServers": {"aamio_wake": {}, "other": {}}},
    {"mcpServers": {"aamio_wake": "bad"}},
    {"mcpServers": {"aamio_wake": {}}, "extra": {}},
])
def test_refuses_unbounded_bridge_config(tmp_path, bad):
    with pytest.raises(ValueError):
        adapter(tmp_path, bridge=bad)


@pytest.mark.parametrize("options", [{"timeout": 0}, {"timeout": float("inf")},
                                     {"budget_usd": -1}, {"budget_usd": True}, {"model": ""}])
def test_limits_are_validated_before_start(tmp_path, options):
    with pytest.raises(ValueError):
        adapter(tmp_path, **options)


def test_paths_are_explicit_owner_choices(tmp_path):
    with pytest.raises(ValueError):
        ClaudeCodeAdapter("claude", str(tmp_path))
    with pytest.raises(ValueError):
        ClaudeCodeAdapter(str(Path(sys.executable).resolve()), str(tmp_path / "missing"))


def test_not_started_is_definite_failure(tmp_path, monkeypatch):
    calls = fake_worker(monkeypatch, error=OSError("not found"))
    with pytest.raises(ClaudeWakeError) as caught:
        adapter(tmp_path).perform(request())
    assert caught.value.uncertain is False
    assert len(calls) == 1


def test_timeout_stops_owned_tree_and_never_retries(tmp_path, monkeypatch):
    calls = fake_worker(monkeypatch, error=subprocess.TimeoutExpired("worker", 1))
    killed = []
    monkeypatch.setattr("aamio.wake_claude._kill_owned_tree", lambda p: killed.append(p.pid))
    with pytest.raises(ClaudeWakeError) as caught:
        adapter(tmp_path, timeout=1).perform(request())
    assert caught.value.uncertain is True
    assert caught.value.session_id == session_id_for("wake-test-1")
    assert len(calls) == 1 and killed == [123456]


def test_nonzero_exit_is_uncertain_even_with_a_receipt(tmp_path, monkeypatch):
    calls = fake_worker(monkeypatch, exitcode=3)
    with pytest.raises(ClaudeWakeError, match="exit 3") as caught:
        adapter(tmp_path).perform(request())
    assert caught.value.uncertain and len(calls) == 1


@pytest.mark.parametrize("change", [{"session_id": str(uuid.uuid4())}, {"subtype": "error_max_budget_usd"},
                                    {"is_error": True}, {"result": None}, {"type": "assistant"}])
def test_receipt_must_prove_success_for_this_attempt(tmp_path, monkeypatch, change):
    receipt = successful_receipt()
    receipt.update(change)
    calls = fake_worker(monkeypatch, result=receipt)
    with pytest.raises(ClaudeWakeError) as caught:
        adapter(tmp_path).perform(request())
    assert caught.value.uncertain and len(calls) == 1


def test_oversized_event_never_starts_worker(tmp_path, monkeypatch):
    calls = fake_worker(monkeypatch)
    with pytest.raises(ClaudeWakeError) as caught:
        adapter(tmp_path).perform(request(context={"pokes": ["x" * (129 * 1024)]}))
    assert caught.value.uncertain is False and calls == []


def test_real_subprocess_bad_json_remains_uncertain(tmp_path):
    worker = adapter(tmp_path)
    worker._command = lambda sid: [sys.executable, "-c", "print('invalid receipt')"]
    with pytest.raises(ClaudeWakeError, match="JSON") as caught:
        worker.perform(request())
    assert caught.value.uncertain


def test_real_subprocess_timeout_is_bounded(tmp_path):
    worker = adapter(tmp_path, timeout=0.2)
    worker._command = lambda sid: [sys.executable, "-c", "import time; time.sleep(20)"]
    with pytest.raises(ClaudeWakeError, match="time limit") as caught:
        worker.perform(request())
    assert caught.value.uncertain


def test_isolated_login_excludes_inherited_provider_credentials(tmp_path, monkeypatch):
    calls = fake_worker(monkeypatch)
    profile = tmp_path / "project-login"
    profile.mkdir()
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
                 "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
                 "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR", "CLAUDE_CODE_USE_BEDROCK",
                 "AWS_PROFILE", "AWS_SECRET_ACCESS_KEY", "GOOGLE_APPLICATION_CREDENTIALS"):
        monkeypatch.setenv(name, "other-provider-or-login")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "global-profile")
    adapter(tmp_path, config_dir=profile, bridge_env={"CLAUDE_CONFIG_DIR": "cannot-override-profile",
                                                   "ANTHROPIC_API_KEY": "cannot-override-login",
                                                   "AAMIO_WAKE_BRIDGE_TOKEN": "bridge-only-token"}).perform(request())
    env = calls[0]["env"]
    assert env["CLAUDE_CONFIG_DIR"] == str(profile)
    assert env["AAMIO_WAKE_BRIDGE_TOKEN"] == "bridge-only-token"
    assert "ANTHROPIC_API_KEY" not in env and "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert "CLAUDE_CODE_USE_BEDROCK" not in env and "AWS_SECRET_ACCESS_KEY" not in env
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in env


def test_config_directory_must_be_absolute_and_existing(tmp_path):
    with pytest.raises(ValueError):
        adapter(tmp_path, config_dir="relative-profile")
    with pytest.raises(ValueError):
        adapter(tmp_path, config_dir=tmp_path / "nonexistent-profile")


def test_expired_grant_does_not_start_a_process(tmp_path, monkeypatch):
    calls = fake_worker(monkeypatch)
    monkeypatch.setattr("aamio.wake_claude.time.time", lambda: 1000.0)
    with pytest.raises(ClaudeWakeError, match="expired") as caught:
        adapter(tmp_path, expires_at=1000).perform(request())
    assert calls == [] and caught.value.uncertain is False


def test_worker_timeout_cannot_outlast_grant(tmp_path, monkeypatch):
    calls = fake_worker(monkeypatch)
    monkeypatch.setattr("aamio.wake_claude.time.time", lambda: 1000.0)
    adapter(tmp_path, timeout=180, expires_at=1007.5).perform(request())
    assert calls[0]["timeout"] == 7.5


def test_expiry_between_check_and_launch_stops_process(tmp_path, monkeypatch):
    calls = fake_worker(monkeypatch)
    times = iter((1000.0, 1002.0))
    monkeypatch.setattr("aamio.wake_claude.time.time", lambda: next(times))
    killed = []
    monkeypatch.setattr("aamio.wake_claude._kill_owned_tree", lambda p: killed.append(p.pid))
    with pytest.raises(ClaudeWakeError) as caught:
        adapter(tmp_path, expires_at=1001).perform(request())
    assert len(calls) == 1 and killed == [123456]
    assert caught.value.uncertain

"""Publisher commands cross the normal add-on process and consent boundary."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
SIGN = ROOT / "addons" / "sign" / "src"
pytestmark = pytest.mark.skipif(not SIGN.is_dir(), reason="aamio-sign is distributed separately")


def test_sign_suite_against_this_core():
    # Keep package metadata left by a local wheel build off the core tests'
    # discovery path. Test the actual checkout in a child, as for aamio-files.
    env = dict(os.environ, PYTHONUTF8="1", PYTHONPATH=os.pathsep.join(map(str, [ROOT / "src", SIGN])))
    result = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests"],
                            cwd=SIGN.parent, env=env, encoding="utf-8", capture_output=True, timeout=90)
    assert result.returncode == 0 and "Ran 0 tests" not in result.stderr, result.stdout + result.stderr


@pytest.fixture
def run(tmp_path):
    def call(*args, code=0, enabled=True):
        env = dict(os.environ, AAMIO_ADDONS="aamio_sign" if enabled else "", PYTHONUTF8="1",
                   PYTHONPATH=os.pathsep.join(map(str, [ROOT / "src", SIGN])))
        result = subprocess.run([sys.executable, "-m", "aamio", "--home", str(tmp_path / "home"), *args],
                                cwd=tmp_path, env=env, encoding="utf-8", capture_output=True, timeout=30)
        assert result.returncode == code, (result.stdout, result.stderr)
        return json.loads(result.stdout) if result.stdout else result.stderr
    return call


def test_sign_shortcuts_require_the_enabled_addon(run, tmp_path):
    for command in ("sign", "verify"):
        assert "addon enable sign" in run(command, "x.zip", code=2, enabled=False)
    assert not (tmp_path / "home").exists()


def test_same_signature_through_both_spellings(run, tmp_path):
    file = tmp_path / "an add-on.zip"
    file.write_bytes(b"abc")
    listed = next(row for row in run("addon", "list")["addons"] if row["name"] == "sign")
    assert listed["contract"] == 2 and listed["mcp_tools"] == ["aamio_addon_sign_verify"]
    key = run("addon", "sign", "keygen")
    assert (tmp_path / "home" / "key").read_bytes() != (tmp_path / "home" / "addons" / "sign" / "publisher.ed25519").read_bytes()
    signed = run("sign", file.name)
    assert signed["kid"] == key["kid"]
    assert run("addon", "sign", "create", file.name) == signed
    args = ("verify", file.name, "--public", key["public"], "--kid", key["kid"])
    assert run(*args)["signature_verified"]
    assert run("addon", "sign", *args)["signature_verified"]
    refused = run("verify", file.name, "--domain", "publisher.example", code=2)
    assert refused["reason"] == "host_not_allowed"
    file.write_bytes(b"abd")
    assert not run(*args, code=3)["signature_verified"]


def test_the_answers_reach_the_command_line(run, tmp_path):
    """A name with Norwegian letters crosses the process both ways, and the exit code tells the answers apart."""
    file = tmp_path / "bl\u00e5b\u00e6r \u00f8.txt"
    file.write_bytes(b"abc")
    key = run("addon", "sign", "keygen")
    assert key["public"] == "aamio-signing-keys.json" and key["publish_at"] == "/.well-known/aamio-signing-keys.json"
    args = ("--public", key["public"])
    missing = run("verify", file.name, *args, code=4)
    assert (missing["status"], missing["signature_verified"]) == ("no_signature", False)
    signed = run("sign", file.name)
    assert signed["record"]["name"] == file.name and (tmp_path / (file.name + ".jws")).is_file()
    assert run("verify", file.name, *args)["record"] == signed["record"]
    renamed = file.with_name("bl\u00e5b\u00e6r \u00f8 (1).txt")
    file.rename(renamed)
    said = run("verify", renamed.name, *args, "--signature", file.name + ".jws", code=3)
    assert (said["reason"], said["content_matches"], said["signed"]["name"]) == ("name_differs", True, file.name)
    assert said["fix"].startswith("Rename your copy to " + file.name)
    keys = json.loads((tmp_path / key["public"]).read_text(encoding="utf-8"))
    keys["keys"].insert(0, {"kty": "RSA", "n": "AQAB", "e": "AQAB"})
    (tmp_path / "with-rsa.json").write_text(json.dumps(keys), encoding="utf-8")
    assert run("verify", renamed.name, "--public", "with-rsa.json", "--signature", file.name + ".jws", code=3)["reason"] == "name_differs"

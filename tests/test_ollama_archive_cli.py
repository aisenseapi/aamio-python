"""Doctor reports the partner home's own archive settings without changing them."""

from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio import storage
from aamio.cli import set_archive
from aamio.client import AamioClient
from aamio.crypto import Keys
from aamio.runtime import Runtime
from aamio_ollama import cli


@pytest.mark.parametrize("mode,max_mb", [
    (None, None), ("days:7", None), ("keep", 1.5), ("days:7", 1.5), ("off", None),
])
def test_doctor_reports_the_effective_archive_policy_without_changing_it(tmp_path, monkeypatch, capsys, mode, max_mb):
    monkeypatch.setenv("AAMIO_HOME", str(tmp_path / "another-home"))
    monkeypatch.setattr(AamioClient, "http", lambda *a, **kw: pytest.fail("unexpected service request"))
    monkeypatch.setattr(cli.model, "installed", lambda port: ["test:1b"])
    monkeypatch.setattr(cli.model, "where", lambda *a, **kw: None)

    home = tmp_path / "partner"
    key = Keys.generate().public
    rt = Runtime(home=str(home))
    try:
        rt.partner_add("terminal", key)
        if mode is not None:
            set_archive(rt, storage.parse_policy(mode, max_mb))
    finally:
        rt.close()

    path = tmp_path / "partner.toml"
    path.write_text('home = "partner"\nmodel = "test:1b"\nallow_https = true\nallowed_keys = ["%s"]\n' % key, encoding="utf-8")
    saved = home / "config.json"
    before = saved.read_bytes() if saved.exists() else None
    assert cli.main(["doctor", "--config", str(path)]) == 0
    assert (saved.read_bytes() if saved.exists() else None) == before
    assert storage.read_policy(home) == storage.parse_policy(mode or "keep", max_mb)

    out = capsys.readouterr().out.lower()
    if mode == "off":
        assert "archive is off" in out
        assert "archive days:" not in out and "archive keep" not in out
        return
    assert "archive" in out and "plaintext" in out
    if mode is None:
        assert "aamio" in out and "archive off" in out and "archive days:7" in out
    else:
        assert "until you remove" not in out and "indefinitely" not in out and "unlimited" not in out
    if mode == "days:7":
        assert "7 days" in out
    if max_mb:
        assert "1.5 mb" in out


def test_doctor_explains_queue_open_error_without_suggesting_start(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    Runtime(home=str(home)).close()
    path = tmp_path / "partner.toml"
    path.write_text('home="home"\nmodel="test:1b"\nopen=true\n', encoding="utf-8")
    db = home / "ollama" / "jobs.sqlite3"
    db.parent.mkdir(exist_ok=True)
    db.touch()

    def unsupported(path):
        raise cli.JobsError("The queue requires SQLite with secure_delete=ON")

    monkeypatch.setattr(cli, "Jobs", unsupported)
    monkeypatch.setattr(cli.model, "installed", lambda port: ["test:1b"])
    monkeypatch.setattr(cli.model, "where", lambda *a, **kw: None)
    monkeypatch.setattr(cli.model, "chat", lambda *a, **kw: "ready")
    assert cli.main(["doctor", "--config", str(path), "--probe"]) == 1
    out = capsys.readouterr().out
    assert "!!    queue:" in out and "secure_delete=ON" in out
    assert "Start answering" not in out

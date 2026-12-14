"""The optional Files terminal takes the home once. Its ordinary add-on commands are separate."""

import subprocess
import sys
from types import SimpleNamespace

import pytest

from aamio import addons, cli


@pytest.fixture
def files(tmp_path, monkeypatch):
    home = tmp_path / "one home"
    home.mkdir()
    calls = []
    rows = [{"name": "files", "distribution": "aamio-files", "module": "aamio_files"}]
    monkeypatch.setattr(addons, "_home", None)
    monkeypatch.setattr(addons, "_cache", {})
    monkeypatch.setattr(addons, "installed", lambda: rows)
    monkeypatch.setattr(addons, "loaded", lambda *args: pytest.fail("parent loaded an add-on"))
    monkeypatch.setattr(cli, "Runtime", lambda *a, **kw: pytest.fail("parent acquired the home"))
    monkeypatch.setattr(subprocess, "run", lambda cmd: calls.append(cmd) or SimpleNamespace(returncode=4))
    (home / "addons.json").write_text('{"enabled":["aamio_files"]}', encoding="utf-8")
    return home, calls, rows


def test_delegates_words_and_exit_code(files):
    home, calls, rows = files
    words = ["--timeout", "30", "receive", "peer", "a folder", "--accept-if", "name=*.csv,max-bytes=1024"]
    assert cli.main(["--home", str(home), "files", *words]) == 4
    assert calls == [[sys.executable, "-I", "-B", "-u", "-X", "utf8", "-m", "aamio_files",
                      "--home=" + str(home), *words]]
    assert not (home / "key").exists()


def test_end_of_options_is_preserved(files):
    home, calls, rows = files
    words = ["send", "--", "-" + "x" * 42, "--home"]
    assert cli.main(["--home=" + str(home), "files", *words]) == 4
    assert calls[0][-len(words):] == words


@pytest.mark.parametrize("invalid", [["--host", "x", "files"], ["--no-archive", "files"],
                                     ["files", "--home=other"], ["files", "--hom", "other"],
                                     ["files", "send", "peer", "--home", "other"]])
def test_no_conflicting_options(files, invalid):
    home, calls, rows = files
    assert cli.main(["--home", str(home), *invalid]) == 2
    assert not calls


@pytest.mark.parametrize("invalid", ["missing", "duplicate", "wrong_dist", "wrong_module", "disabled", "bad_list"])
def test_only_one_installed_and_enabled_files(files, invalid):
    home, calls, rows = files
    if invalid == "missing":
        rows.clear()
    elif invalid == "duplicate":
        rows.append(dict(rows[0]))
    elif invalid == "wrong_dist":
        rows[0]["distribution"] = "other"
    elif invalid == "wrong_module":
        rows[0]["module"] = "other"
    elif invalid == "disabled":
        (home / "addons.json").unlink()
    else:
        (home / "addons.json").write_text("not json", encoding="utf-8")
    assert cli.main(["--home", str(home), "files", "send", "bob", "x"]) == 2
    assert not calls

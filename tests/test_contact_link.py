"""aamio contact show and aamio contact inspect, and their MCP tools, against testdata/contact_vectors.json.

The file is made by tools/contact-vectors.py in the service's repository, and the other clients are held to it too, so
a link one client makes or checks is made or checked alike by the rest. Every case runs here through the command line
as a process of its own, with its bytes on standard input or its home on disk, and every case a JSON string can carry
runs through the MCP tools as well.

show reads the key file and nothing else, and inspect reads standard input and nothing else: neither makes a folder or
a file, takes the home's lock or asks the network. Each home here lives in the test's own folder, and AAMIO_HOME, HOME
and USERPROFILE point there as well, so that nothing a test runs can reach a home of the machine's.
"""

import io
import json
import os
import re
import socket
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SOURCE = os.path.join(ROOT, "src")
sys.path.insert(0, SOURCE)

from aamio import addons, cli, contact_link, mcp_server  # noqa: E402
from aamio.runtime import Runtime  # noqa: E402

with open(os.path.join(ROOT, "testdata", "contact_vectors.json"), "rb") as handle:
    VECTORS = json.loads(handle.read().decode("utf-8"))

ALICE = next(case for case in VECTORS["show"] if case["name"] == "a home with a key")
LINK = ALICE["expect"]["link"]
SERVICE = ("AAMIO_HOST", "AAMIO_BOARD")
# A time long past, given to the files of a home before a command runs: a file written again in the same instant
# would keep its time on a coarse clock, and one written now never has this one.
LONG_AGO = 1_000_000_000 * 10 ** 9


def named(cases):
    return pytest.mark.parametrize("case", cases, ids=[case["name"] for case in cases])


def environment(place, given=None):
    """The environment of one command: this process's, with no aamio setting but the case's and every home in place.

    The proxies point where nothing listens. Nothing here asks the network, and if something did, it would get no
    further than this machine.
    """
    env = {name: value for name, value in os.environ.items() if not name.upper().startswith("AAMIO_") and name.lower() not in ("no_proxy", "http_proxy", "https_proxy")}
    env.update(PYTHONPATH=SOURCE, PYTHONDONTWRITEBYTECODE="1", AAMIO_HOME=str(place / "default-home"), HOME=str(place / "user"),
               USERPROFILE=str(place / "user"), HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9")
    env.update(given or {})
    (place / "user").mkdir(exist_ok=True)
    return env


def aamio(place, *words, given=b"", env=None):
    done = subprocess.run([sys.executable, "-m", "aamio", *words], input=given, capture_output=True, env=environment(place, env), cwd=str(place), timeout=120)
    return done.returncode, done.stdout.decode("utf-8"), done.stderr.decode("utf-8")


def silent(place, *words):
    """One command with standard input open and nothing ever written to it: one that read it would wait until the timeout."""
    with subprocess.Popen([sys.executable, "-m", "aamio", *words], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          env=environment(place), cwd=str(place)) as process:
        try:
            code = process.wait(timeout=60)
        finally:
            process.stdin.close()
        return code, process.stdout.read().decode("utf-8"), process.stderr.read().decode("utf-8")


def home_for(place, case):
    """The home a show case describes, in place: none, an empty folder, or a folder with exactly that key file."""
    home = place / "home"
    if case.get("home") == "missing":
        return home
    home.mkdir()
    if "key_file" in case:
        (home / "key").write_bytes(case["key_file"].encode("utf-8"))
        os.utime(home / "key", ns=(LONG_AGO, LONG_AGO))
    os.utime(home, ns=(LONG_AGO, LONG_AGO))
    return home


def snapshot(home):
    """What is in a home and when each was written, the folder's own time included; None when there is no home."""
    if not os.path.exists(home):
        return None
    return os.stat(home).st_mtime_ns, {name: os.stat(os.path.join(home, name)).st_mtime_ns for name in sorted(os.listdir(home))}


def nothing_made_by_default(place):
    assert not (place / "default-home").exists(), "the home AAMIO_HOME names was not made"
    assert os.listdir(place / "user") == [], "and nothing was made in the user's folder, ~/.aamio among it"


def repeated(words, given):
    """The pieces of what was given that a refusal's words repeat: runs of 8 or more of what keys and prefixes are made of."""
    text = given.decode("utf-8", "replace")
    return sorted({piece for piece in re.findall(r"[A-Za-z0-9_-]{8,}", text) if piece in words})


def refused(said, code, case, given=b""):
    assert set(said) == {"error", "error_code"} and said["error_code"] == case["expect"]["error_code"], said
    assert code == 1 and isinstance(said["error"], str) and said["error"]
    assert repeated(said["error"], given) == [], "a refusal repeats nothing of what it was given"


def call(runtime, name, arguments):
    reply = mcp_server.handle(runtime, {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": name, "arguments": arguments}})
    result = reply["result"]
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    return result


# ---------------------------------------------------------------- the file --

def test_the_file_is_the_one_these_rules_are_made_from():
    assert VECTORS["version"] == 1 and VECTORS["limit_bytes"] == contact_link.LIMIT == 4096
    assert VECTORS["show_note"] == contact_link.SHOW_NOTE and VECTORS["inspect_note"] == contact_link.INSPECT_NOTE
    # At least as many as there were: a case may be added in the generator, and none may go missing on its way here.
    assert len(VECTORS["inspect"]) >= 40 and len(VECTORS["show"]) >= 12
    assert len(contact_link.SMALL_ORDER) == 7, "seven encodings, each with the sign bit either way"


# ----------------------------------------------------- on the command line --

@named(VECTORS["show"])
def test_show(case, tmp_path):
    home = home_for(tmp_path, case)
    before = snapshot(home)
    code, out, err = aamio(tmp_path, "--home", str(home), "contact", "show", env=case.get("env"))
    said = json.loads(out)
    if "error_code" in case["expect"]:
        refused(said, code, case)
    else:
        assert code == 0 and said == case["expect"], (out, err)
        assert list(said) == ["kind", "link", "key", "hash_prefix", "note"]
    assert err == ""
    assert snapshot(home) == before, "nothing in the home was made, written again or taken away"
    if case.get("home") == "missing":
        assert not home.exists(), "and a home that was not there is not there afterwards"
    nothing_made_by_default(tmp_path)


@named(VECTORS["inspect"])
def test_inspect(case, tmp_path):
    given = bytes.fromhex(case["input_hex"])
    code, out, err = aamio(tmp_path, "contact", "inspect", given=given)
    said = json.loads(out)
    if "error_code" in case["expect"]:
        refused(said, code, case, given)
    else:
        assert code == 0 and said == case["expect"], (out, err)
    assert err == ""
    nothing_made_by_default(tmp_path)


def test_show_takes_its_home_from_aamio_home_when_no_home_is_given(tmp_path):
    home = home_for(tmp_path, ALICE)
    code, out, _ = aamio(tmp_path, "contact", "show", env={"AAMIO_HOME": str(home)})
    assert code == 0 and json.loads(out) == ALICE["expect"]


@pytest.mark.parametrize("host, env, answered", [
    ("https://aamio.at", {}, True),
    ("https://aamio.at//", {}, True),
    ("https://aamio.at", {"AAMIO_HOST": "http://127.0.0.1:9"}, True),
    (None, {"AAMIO_HOST": "", "AAMIO_BOARD": ""}, True),
    (None, {"AAMIO_BOARD": "https://board.aamio.at/"}, True),
    ("http://127.0.0.1:9", {}, False),
    ("https://aamio.at.example", {}, False),
    ("HTTPS://AAMIO.AT", {}, False),
    ("https://aamio.at", {"AAMIO_BOARD": "http://127.0.0.1:9"}, False),
    (None, {"AAMIO_HOST": "/"}, False),
], ids=["the public service", "with slashes after it", "given over another in AAMIO_HOST", "empty, which is unset",
        "the public board with a slash", "a copy of the service", "a host that begins the same", "in capitals",
        "with a board of its own", "a slash alone, which the runtime would take as a host"])
def test_show_judges_the_service_it_is_given_before_the_key(host, env, answered, tmp_path):
    # Missing, so that a refusal can only be the service's: the service is said before the key.
    home = tmp_path / "home"
    code, out, _ = aamio(tmp_path, "--home", str(home), *(["--host", host] if host else []), "contact", "show", env=env)
    assert (code, json.loads(out)["error_code"]) == ((1, "identity_required") if answered else (1, "public_service_only"))
    assert not home.exists()


def test_show_answers_while_a_runtime_holds_the_home(tmp_path, monkeypatch):
    """The link is wanted beside a running server, and a command that took the lock would stop there."""
    for name in SERVICE:
        monkeypatch.delenv(name, raising=False)
    home = home_for(tmp_path, ALICE)
    runtime = Runtime(home=str(home), host="http://127.0.0.1:9", archive=False)
    try:
        before = snapshot(home)
        code, out, err = aamio(tmp_path, "--home", str(home), "contact", "show")
        assert code == 0 and json.loads(out) == ALICE["expect"], (out, err)
        assert snapshot(home) == before, "the lock and every file the runtime holds are as they were"
    finally:
        runtime.release()


class Given:
    """Standard input for main in this process: bytes as a pipe brings them, or a terminal that must not be read."""

    def __init__(self, data=None, terminal=False):
        self.terminal = terminal
        self.buffer = io.BytesIO(data) if data is not None else self

    def isatty(self):
        return self.terminal

    def read(self, *size):
        raise AssertionError("standard input was read")


@pytest.fixture
def no_runtime_no_add_on_no_network(monkeypatch):
    """Everything contact must not do, made to fail: a runtime, the add-ons, and the network."""

    def not_for_contact(*args, **kwargs):
        raise AssertionError("aamio contact went beyond what it reads")

    monkeypatch.setattr(cli, "Runtime", not_for_contact)
    monkeypatch.setattr(addons, "loaded", not_for_contact)
    for name in ("socket", "create_connection", "getaddrinfo"):
        monkeypatch.setattr(socket, name, not_for_contact)
    for name in SERVICE:
        monkeypatch.delenv(name, raising=False)


def test_neither_builds_a_runtime_loads_an_add_on_or_asks_the_network(tmp_path, monkeypatch, capsys, no_runtime_no_add_on_no_network):
    home = home_for(tmp_path, ALICE)
    before = snapshot(home)
    assert cli.main(["--home", str(home), "contact", "show"]) == 0
    assert json.loads(capsys.readouterr().out) == ALICE["expect"]
    assert snapshot(home) == before
    monkeypatch.setattr(sys, "stdin", Given(LINK.encode("ascii") + b"\n"))
    monkeypatch.setenv("AAMIO_HOME", str(tmp_path / "default-home"))
    assert cli.main(["contact", "inspect"]) == 0
    assert json.loads(capsys.readouterr().out) == dict(ALICE["expect"], note=VECTORS["inspect_note"])
    assert not (tmp_path / "default-home").exists()


def test_inspect_at_a_terminal_is_a_usage_error_and_reads_nothing(tmp_path, monkeypatch, capsys, no_runtime_no_add_on_no_network):
    monkeypatch.setattr(sys, "stdin", Given(terminal=True))
    monkeypatch.setenv("AAMIO_HOME", str(tmp_path / "default-home"))
    assert cli.main(["contact", "inspect"]) == 2
    said = capsys.readouterr()
    assert said.out == "" and "standard input" in said.err and "terminal" in said.err
    monkeypatch.setattr(sys, "stdin", None)
    assert cli.main(["contact", "inspect"]) == 2
    assert "standard input" in capsys.readouterr().err
    assert not (tmp_path / "default-home").exists()


def test_help_answers_without_reading_standard_input(tmp_path):
    code, out, err = silent(tmp_path, "contact", "inspect", "--help")
    said = " ".join(out.split())
    assert code == 0 and err == "" and "standard input" in said and "printf '%s' LINK | aamio contact inspect" in said, out
    nothing_made_by_default(tmp_path)


def test_a_contact_given_as_an_argument_is_a_usage_error_that_repeats_nothing(tmp_path):
    code, out, err = silent(tmp_path, "contact", "inspect", LINK)
    assert code == 2 and out == "" and "standard input" in err and LINK not in err and ALICE["expect"]["key"] not in err
    code, out, err = silent(tmp_path, "contact", "inspect", "-" + ALICE["expect"]["key"][1:])
    assert code == 2 and out == "" and ALICE["expect"]["key"][1:] not in err, "and so is a word that looks like an option, as a key may"
    code, out, _ = silent(tmp_path, "--home", str(tmp_path / "home"), "contact", "show", "more")
    assert code == 2 and out == ""
    nothing_made_by_default(tmp_path)
    assert not (tmp_path / "home").exists()


def test_inspect_never_makes_the_home_it_would_otherwise_use(tmp_path):
    for given in (LINK.encode("ascii"), b"no contact at all", b""):
        code, out, _ = aamio(tmp_path, "contact", "inspect", given=given)
        assert code in (0, 1) and json.loads(out)
        code, out, _ = aamio(tmp_path, "--home", str(tmp_path / "given-home"), "contact", "inspect", given=given)
        assert code in (0, 1) and json.loads(out)
    nothing_made_by_default(tmp_path)
    assert not (tmp_path / "given-home").exists()


def test_a_null_device_is_empty_input_and_no_terminal(tmp_path):
    """isatty is true of NUL on Windows. Read as a terminal, `< NUL` was a usage error there and empty input elsewhere."""
    done = subprocess.run([sys.executable, "-m", "aamio", "contact", "inspect"], stdin=subprocess.DEVNULL, capture_output=True,
                          env=environment(tmp_path), cwd=str(tmp_path), timeout=120)
    assert done.returncode == 1 and json.loads(done.stdout)["error_code"] == "contact_empty", done.stderr


# ------------------------------------------------------------------ over MCP --

def test_the_two_tools_are_listed_as_the_contract_says():
    listed = {tool["name"]: tool for tool in mcp_server.TOOLS}
    hints = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
    show, inspect = listed["aamio_contact_show"], listed["aamio_contact_inspect"]
    assert show["inputSchema"] == {"type": "object", "properties": {}, "additionalProperties": False}
    assert inspect["inputSchema"] == {"type": "object", "properties": {"contact": {"type": "string", "minLength": 1, "maxLength": 4096}},
                                      "additionalProperties": False, "required": ["contact"]}
    assert show["annotations"] == hints and inspect["annotations"] == hints
    assert show["description"] == ("This home's contact link, https://poke.aamio.at/PREFIX#key=KEY, made here from its key. Anyone who has it can ask "
                                   "you to get in touch with a poke. Reads nothing but the key and asks nothing of the network; refuses with "
                                   "public_service_only when this runtime uses another service.")
    assert inspect["description"] == ("Check a contact link or a public key someone gave you, here and without the network: whether it is well formed "
                                      "and its key matches its prefix. It does not say who holds the key, opens no inbox, sends nothing and trusts nothing.")
    assert all(tool["annotations"]["openWorldHint"] is True for name, tool in listed.items() if not name.startswith("aamio_contact_")), "the others as before"


@named([case for case in VECTORS["inspect"] if not case.get("cli_only")])
def test_inspect_over_mcp(case, no_runtime_no_add_on_no_network):
    given = bytes.fromhex(case["input_hex"])
    for result in (call(None, "aamio_contact_inspect", {"contact": given.decode("utf-8")}),
                   mcp_server.dispatch(None, "aamio_contact_inspect", {"contact": given.decode("utf-8")})):
        if "error_code" in case["expect"]:
            assert result["isError"] is True
            refused(result["structuredContent"], 1, case, given)
        else:
            assert result["isError"] is False and result["structuredContent"] == case["expect"]


# The server's runtime has its key, or it would not run: a home with no key or a key file that is not one is the command
# line's to answer. The cases left are those the runtime's own key and its service decide.
@named([case for case in VECTORS["show"] if "error_code" not in case["expect"] or case["expect"]["error_code"] == "public_service_only"])
def test_show_over_mcp(case, tmp_path, monkeypatch):
    for name in SERVICE:
        monkeypatch.delenv(name, raising=False)
    for name, value in case.get("env", {}).items():
        monkeypatch.setenv(name, value)
    runtime = Runtime(home=str(home_for(tmp_path, case)), archive=False)
    try:
        for name in ("socket", "create_connection", "getaddrinfo"):
            monkeypatch.setattr(socket, name, lambda *args, **kwargs: pytest.fail("aamio_contact_show asked the network"))
        result = call(runtime, "aamio_contact_show", {})
        if "error_code" in case["expect"]:
            assert result["isError"] is True
            refused(result["structuredContent"], 1, case)
        else:
            assert result["isError"] is False and result["structuredContent"] == case["expect"]
    finally:
        runtime.release()


def test_mcp_judges_the_contact_in_bytes_and_the_rest_as_any_tool_does(no_runtime_no_add_on_no_network):
    # 2049 characters, and 4098 bytes in UTF-8: within the schema's count, past the rule's.
    assert call(None, "aamio_contact_inspect", {"contact": "\u00e9" * 2049})["structuredContent"]["error_code"] == "contact_too_long"
    assert call(None, "aamio_contact_inspect", {"contact": "\u00e9" * 2048})["structuredContent"]["error_code"] == "contact_unknown"
    for arguments in ({}, {"contact": 7}, {"contact": None}, {"contact": LINK, "key": "x"}):
        result = call(None, "aamio_contact_inspect", arguments)
        assert result["isError"] is True and result["structuredContent"]["error_code"] == "invalid_arguments", arguments
        assert result["structuredContent"]["fix"] == mcp_server.ARGUMENTS_FIX
    result = call(None, "aamio_contact_show", {"home": "elsewhere"})
    assert result["isError"] is True and result["structuredContent"]["error_code"] == "invalid_arguments"
    # Half of a surrogate pair: refused before any tool runs, as every argument is, and given straight to the tool it
    # is what bytes that are not UTF-8 are.
    assert call(None, "aamio_contact_inspect", {"contact": "\ud800"})["structuredContent"]["error_code"] == "invalid_arguments"
    assert mcp_server.dispatch(None, "aamio_contact_inspect", {"contact": LINK + "\ud800"})["structuredContent"]["error_code"] == "contact_unknown"

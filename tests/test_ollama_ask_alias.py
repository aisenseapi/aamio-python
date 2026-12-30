"""One fixed HTTPS lookup can choose a field partner. No network or home is used here."""

import http.client
import pathlib
import ssl
import sys
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "programs" / "ollama" / "src"))

from aamio.crypto import Keys
from aamio_ollama import cli, client

ALIAS = "https://aamio.at/ask"


@pytest.fixture
def lookup(monkeypatch):
    trace = []
    reply = SimpleNamespace(status=302, headers=http.client.HTTPMessage(), failure=None, trace=trace)

    class Connection:
        def __init__(self, host, *, timeout, context):
            assert host == "aamio.at" and timeout == 5
            assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
            trace.append("connect")

        def request(self, method, path):
            trace.append((method, path))

        def getresponse(self):
            if reply.failure:
                raise reply.failure
            return nullcontext(reply)

        def close(self):
            trace.append("close")

    monkeypatch.setattr(client.http.client, "HTTPSConnection", Connection)
    monkeypatch.setattr(client, "AamioClient", lambda *a, **kw: pytest.fail("unexpected inbox or board connection"))
    return reply


def test_ask_help_shows_explicit_choices_and_how_to_switch_back(lookup, capsys):
    with pytest.raises(SystemExit) as result:
        cli.main(["ask", "--help"])
    assert result.value.code == 0
    help_text = capsys.readouterr().out
    for part in ("--poke " + ALIAS, "optional default", "--poke KEY", "https://poke.aamio.at/PREFIX#key=KEY",
                 "doctor --config partner.toml", "ask model", "omit --poke", "switch back", "no fallback"):
        assert part in help_text
    assert lookup.trace == []


def test_custom_bot_failure_never_retries_the_public_alias(lookup, monkeypatch):
    key = Keys.generate().public
    attempts = []

    def unavailable(target, question, **kwargs):
        attempts.append(target)
        raise client.KnockFailed("unavailable")

    monkeypatch.setattr(client, "knock", unavailable)
    for target in (key, client.poke_url(key)):
        assert cli.main(["ask", "--poke", target, "14 + 19?"]) == 2
    assert attempts == [key, key]
    assert lookup.trace == []


@pytest.mark.parametrize("from_env", [True, False])
def test_cli_rejects_the_public_alias_on_a_private_service_before_lookup(lookup, monkeypatch, capsys, from_env):
    host = "https://private.example"
    if from_env:
        monkeypatch.setenv("AAMIO_HOST", host)
    options = [] if from_env else ["--host", host]
    assert cli.main(["ask", "--poke", ALIAS, "Hello", "--board", "https://board.example", *options]) == 2
    assert "public service" in capsys.readouterr().err
    assert not lookup.trace


def test_alias_looks_up_once_per_ask_and_tracks_a_change(lookup, monkeypatch, capsys):
    asked = []

    def knock(key, question, **kwargs):
        asked.append((key, question))
        return {"kind": "answer", "text": "33"}

    monkeypatch.setattr(client, "knock", knock)
    for target in (ALIAS, ALIAS + "/"):
        key = Keys.generate().public
        del lookup.headers["Location"]
        lookup.headers["location"] = client.poke_url(key)
        assert cli.main(["ask", "--poke", target, "14 + 19?"]) == 0
        assert capsys.readouterr().out.strip() == "33"
        assert asked[-1] == (key, "14 + 19?")
    assert len(asked) == 2
    assert lookup.trace == ["connect", ("HEAD", "/ask"), "close"] * 2


def test_direct_keys_and_links_need_no_lookup_and_near_misses_are_local(lookup):
    key = Keys.generate().public
    assert client.poke_key(key) == client.poke_key(client.poke_url(key)) == key
    for target in ("http://aamio.at/ask", "https://aamio.at.example/ask", "https://aamio.at@localhost/ask",
                   "https://aamio.at:443/ask", ALIAS + "?", ALIAS + "#", ALIAS + "/?x=1", ALIAS + "#key=" + key,
                   ALIAS + "//", ALIAS + "\n", " " + ALIAS, "https://aamio.at/ASK"):
        with pytest.raises(client.KnockFailed):
            client.knock(target, "never sent")
    assert lookup.trace == []


@pytest.mark.parametrize("status", [200, 301, 303, 307, 308, 404, 500])
def test_only_302_can_name_a_partner(lookup, status):
    lookup.status = status
    lookup.headers["Location"] = client.poke_url(Keys.generate().public)
    with pytest.raises(client.KnockFailed):
        client.knock(ALIAS, "never sent")
    assert lookup.trace == ["connect", ("HEAD", "/ask"), "close"]


def test_exactly_one_canonical_full_link_required_before_any_post(lookup):
    key = Keys.generate().public
    link = client.poke_url(key)
    mismatch = "https://poke.aamio.at/00000000#key=" + key
    if mismatch == link:
        mismatch = mismatch.replace("00000000", "11111111", 1)
    for values in ([], [""], [link, link], [key], [ALIAS], [ALIAS + "/"], ["/ask"], [link.split("#")[0]],
                   [link + "&extra=1"], [link.replace("https:", "http:")], [link.replace(".at/", ".at.example/")],
                   [mismatch], [client.poke_url("A" * 42 + "B")]):
        del lookup.headers["Location"]
        for value in values:
            lookup.headers["Location"] = value
        lookup.trace.clear()
        with pytest.raises(client.KnockFailed):
            client.knock(ALIAS, "never sent")
        assert lookup.trace == ["connect", ("HEAD", "/ask"), "close"]


@pytest.mark.parametrize("error", [ssl.SSLCertVerificationError(), TimeoutError(), http.client.BadStatusLine("invalid")])
def test_lookup_failure_stops_before_opening_an_inbox(lookup, error, capsys):
    lookup.failure = error
    assert cli.main(["ask", "--poke", ALIAS, "never sent"]) == 2
    result = capsys.readouterr()
    assert not result.out and "could not look up" in result.err and "never sent" not in result.err
    assert lookup.trace == ["connect", ("HEAD", "/ask"), "close"]

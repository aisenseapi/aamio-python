"""The share wizard on a temporary loopback port, with no model, worker or live inbox."""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
import sys
import threading
import tomllib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "programs/ollama/src")]

from aamio.crypto import Keys, b64url, hash_prefix
from aamio_ollama import client, config, faq, model, share, share_ui


FAQ = {"only": True, "approved": [{"question": "Pris?", "answer": "Gratis."}]}
PUBLIC = {**FAQ, "open": True, "consent": True}


class Browser:
    def __init__(self, server):
        self.server = server
        self.session = server.session
        self.headers = {"Host": server.authority, "Origin": server.origin, "X-Aamio-Share": server.token,
                        "Content-Type": "application/json"}

    def request(self, path, data=None, *, method="POST", headers=None, extra=(), length=None):
        conn = HTTPConnection(*self.server.server_address, timeout=4)
        payload = data if isinstance(data, bytes) else json.dumps(data or {}).encode()
        try:
            conn.putrequest(method, path, skip_host=True)
            for name, value in (self.headers if headers is None else headers).items():
                conn.putheader(name, value)
            for name, value in extra:
                conn.putheader(name, value)
            if method == "POST":
                conn.putheader("Content-Length", str(len(payload) if length is None else length))
            conn.endheaders(payload if method == "POST" else None)
            with conn.getresponse() as response:
                assert response.getheader("Access-Control-Allow-Origin") is None
                assert response.getheader("Cache-Control") == "no-store"
                assert response.getheader("Referrer-Policy") == "no-referrer"
                assert "frame-ancestors 'none'" in response.getheader("Content-Security-Policy")
                body = response.read()
                if body and response.headers.get_content_type() == "application/json":
                    body = json.loads(body)
                return response.status, body
        finally:
            conn.close()


@pytest.fixture
def ui(monkeypatch):
    ollama = Mock(side_effect=AssertionError("Unexpected Ollama call"))
    monkeypatch.setattr(model, "_call", ollama)
    session = Mock(spec=share_ui.Session)
    session.start.return_value = {"running": True}
    session.status.return_value = {"running": False}
    session.stop.return_value = {"running": False}
    with share_ui._Server(session) as server:
        assert server.server_address[0] == "127.0.0.1" and server.server_port > 0
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield Browser(server)
        finally:
            server.shutdown()
            thread.join(timeout=3)
            assert not thread.is_alive()
    ollama.assert_not_called()


def test_launch_keeps_token_in_fragment_and_closes_session_on_interrupt(tmp_path, monkeypatch, capsys):
    session = Mock(spec=share_ui.Session)
    monkeypatch.setattr(share_ui, "Session", Mock(return_value=session))
    browser = Mock()
    monkeypatch.setattr(share_ui.webbrowser, "open", browser)
    servers = []

    def interrupt(server):
        servers.append(server)
        raise KeyboardInterrupt

    monkeypatch.setattr(share_ui._Server, "serve_forever", interrupt)
    assert share_ui.launch(SimpleNamespace(directory=tmp_path, no_browser=True, terminal=False)) == 0
    server, = servers
    assert server.origin + "/#" + server.token in capsys.readouterr().out
    assert server.socket.fileno() == -1
    browser.assert_not_called()
    session.close.assert_called_once_with()


def test_only_the_index_is_served_and_no_get_can_start_a_session(ui):
    host = {"Host": ui.server.authority}
    code, page = ui.request("/", method="GET", headers=host)
    assert code == 200 and page == share_ui.INDEX.read_bytes()
    assert b"X-Aamio-Share" in page and ui.server.token.encode() not in page
    for path in ("/start", "/status", "/share.py", "/../partner.toml", "/?draft=private"):
        assert ui.request(path, method="GET", headers=host)[0] == 404
    for method in ("PUT", "OPTIONS", "HEAD", "DELETE"):
        assert ui.request("/start", method=method)[0] == 405
    assert ui.request("/run")[0] == 404
    assert not ui.session.mock_calls


def test_exact_host_origin_and_token_required_once_on_every_post(ui):
    for name, wrong in (("Host", "localhost"), ("Origin", "null"),
                        ("Origin", ui.server.origin + ".example"), ("X-Aamio-Share", "other")):
        headers = dict(ui.headers)
        del headers[name]
        assert ui.request("/status", headers=headers)[0] == 403
        headers[name] = wrong
        assert ui.request("/status", headers=headers)[0] == 403
        assert ui.request("/status", extra=[(name, ui.headers[name])])[0] == 403
        if name != "X-Aamio-Share":
            assert ui.request("/", method="GET", headers=headers)[0] == 403
    for path in share_ui.FIELDS:
        assert ui.request(path, headers={"Host": ui.server.authority, "Origin": ui.server.origin})[0] == 403
    assert not ui.session.mock_calls


def test_early_rejection_survives_a_body_still_in_transit(ui):
    headers = {**ui.headers, "X-Aamio-Share": "wrong"}
    for size in (2, 8192, share_ui.MAX_BODY):
        assert ui.request("/stop", b" " * size, headers=headers)[0] == 403
    assert not ui.session.mock_calls
    assert ui.request("/status") == (200, {"running": False})


def test_bad_lengths_encodings_and_non_unique_json_never_reach_session(ui):
    assert ui.request("/stop", b"", length=share_ui.MAX_BODY + 1)[0] == 413
    assert ui.request("/stop", b"", length="9" * 40)[0] == 413
    assert ui.request("/stop", b"", length="-1")[0] == 400
    assert ui.request("/stop", extra=[("Content-Length", "2")])[0] == 400
    assert ui.request("/stop", headers={**ui.headers, "Content-Type": "text/plain"})[0] == 415
    for head in [("Content-Type", "application/json"), ("Content-Encoding", "gzip"),
                 ("Transfer-Encoding", "chunked")]:
        assert ui.request("/stop", extra=[head])[0] == 415
    for body in (b"{", b"[]", b"\xff"):
        assert ui.request("/start", body)[0] == 400
    duplicate = json.dumps({"draft": PUBLIC}).replace('"open": true', '"open": false, "open": true')
    assert ui.request("/review", duplicate.encode())[0] == 400
    assert ui.request("/stop", b"{}" + b" " * (share_ui.MAX_BODY - 2)) == (200, {"running": False})
    ui.session.stop.assert_called_once_with()
    ui.session.start.assert_not_called()


def test_model_and_facts_pass_only_the_requested_name(ui, monkeypatch):
    installed = Mock(return_value=["small:1b"])
    facts = Mock(return_value={"model": "small:1b", "family": "small"})
    monkeypatch.setattr(share, "installed", installed)
    monkeypatch.setattr(share, "facts", facts)
    assert ui.request("/models") == (200, {"models": installed.return_value})
    assert ui.request("/facts", {"model": "small:1b"}) == (200, facts.return_value)
    installed.assert_called_once_with()
    facts.assert_called_once_with("small:1b")
    assert not ui.session.mock_calls


def test_no_raw_toml_paths_or_alternate_hosts_and_ports(ui):
    for field in ("path", "home", "host", "directory", "port", "sources", "board", "config", "toml"):
        assert ui.request("/review", {"draft": dict(PUBLIC, **{field: "local.txt"})})[0] == 400
    for path, data in [("/models", {"port": 1234}), ("/facts", {"model": "x", "path": "file"}),
                       ("/preview", {"draft": FAQ, "question": "Pris?", "path": "../notes"}),
                       ("/start", {"confirm": "", "config": "open = true"}),
                       ("/stop", {"directory": "."}), ("/status", {"file": "partner.toml"})]:
        assert ui.request(path, data)[0] == 400
    assert ui.request("/review", {"draft": dict(PUBLIC, consent=False)})[0] == 400
    assert not ui.session.mock_calls


def test_faq_preview_needs_no_ollama_or_identity_and_cannot_start_a_share(ui):
    for question, answer, source in [(" PRIS? ", "Gratis.", "faq"), ("Annet?", faq.MISSING, "missing")]:
        assert ui.request("/preview", {"draft": FAQ, "question": question}) == (
            200, {"answer": answer, "source": source})
    assert ui.request("/start", {"confirm": "yes"})[0] == 400
    assert not ui.session.mock_calls


ENGLISH = [("X-Aamio-Language", "en")]


def test_english_page_and_independent_request_locales(ui):
    ui.server.lang = "en"
    code, page = ui.request("/", method="GET", headers={"Host": ui.server.authority})
    assert code == 200 and b'<html lang="en">' in page and ui.server.token.encode() not in page
    for extra, notice in [((), faq.MISSING_EN), ([("X-Aamio-Language", "nb")], faq.MISSING),
                          ((), faq.MISSING_EN)]:
        assert ui.request("/preview", {"draft": FAQ, "question": "Other?"}, extra=extra) == (
            200, {"answer": notice, "source": "missing"})
        assert ui.request("/preview", {"draft": FAQ, "question": "Pris?"}, extra=extra) == (
            200, {"answer": "Gratis.", "source": "faq"})
    assert ui.request("/review", {"draft": dict(PUBLIC, consent=False)}) == (
        400, {"error": "Confirm that people you do not know may ask questions."})
    assert not ui.session.mock_calls


@pytest.mark.parametrize("langs", [["en", "nb"], ["en", "en"], ["EN"], ["no"], [""], ["es"]])
def test_reject_ambiguous_or_unavailable_ui_languages(ui, langs):
    assert ui.request("/review", {"draft": PUBLIC},
                      extra=[("X-Aamio-Language", lang) for lang in langs])[0] == 400
    assert ui.server.review is None
    assert not ui.session.mock_calls


def test_language_change_requires_fresh_review_even_with_original_ticket(ui):
    _, review = ui.request("/review", {"draft": PUBLIC}, extra=ENGLISH)
    assert tomllib.loads(review["config"])["faq_language"] == "en"
    data = {"confirm": review["ticket"]}
    assert ui.request("/start", data)[0] == 400
    assert ui.request("/start", data, extra=ENGLISH)[0] == 400
    ui.session.start.assert_not_called()
    _, again = ui.request("/review", {"draft": PUBLIC})
    assert "faq_language" not in tomllib.loads(again["config"])
    assert ui.request("/start", {"confirm": again["ticket"]})[0] == 200
    ui.session.start.assert_called_once_with(again["config"], "")


def test_english_document_search_fallback_and_original_content(ui, monkeypatch):
    monkeypatch.setattr(share, "facts", lambda name, **kw: {"model": name})
    draft = dict(open=True, consent=True, model="tiny:1b", document="Helg og høytid.",
                 info=True, owner={"maker": "Norsk"}, approved=FAQ["approved"])
    for extra, message in [(ENGLISH, faq.MISSING_EN), ([], faq.MISSING)]:
        status, result = ui.request("/review", {"draft": draft}, extra=extra)
        assert status == 200
        cfg = tomllib.loads(result["config"])
        assert cfg["knowledge"]["docs"]["missing"] == message
        assert "faq_language" not in cfg
        assert result["document"] == draft["document"] and result["details"]["maker"] == "Norsk"
        assert faq.lookup(config.parse(cfg), "Pris?") == ("Gratis.", "faq")
    ui.session.start.assert_not_called()


def test_english_canonical_public_invitation_appears_on_start_and_status_only(ui):
    key = Keys.generate().public
    state = {"running": True, "open": True, "url": client.poke_url(key), "key": key}
    ui.session.start.return_value = ui.session.status.return_value = state
    expected = f"https://aisense.no/try-aamio#ask-a-model&to={hash_prefix(key)}&key={key}"
    _, review = ui.request("/review", {"draft": PUBLIC}, extra=ENGLISH)
    assert "ask_url" not in review
    for path, data in [("/start", {"confirm": review["ticket"]}), ("/status", {})]:
        assert ui.request(path, data, extra=ENGLISH) == (200, dict(state, ask_url=expected))
    assert "ask_url" not in state
    assert "ask_url" not in ui.request("/stop")[1]
    ui.session.start.assert_called_once_with(review["config"], "")


def test_ask_link_is_never_resolved_and_requires_exact_public_session(monkeypatch):
    monkeypatch.setattr(client, "_ask_link", Mock(side_effect=AssertionError("no network")))
    key = Keys.generate().public
    public = dict(key=key, url=client.poke_url(key), open=True, running=True)
    malformed = b64url(bytes(32))[:-1] + "B"
    for change in (dict(open=False), dict(running=False), dict(url=""), dict(key=None),
                   dict(key=client.ASK_ALIAS), dict(url=client.poke_url(Keys.generate().public)),
                   dict(key=malformed, url=client.poke_url(malformed)), dict(url=public["url"] + "&extra=1")):
        assert share_ui.ask_url({**public, **change}) == ""
    client._ask_link.assert_not_called()


def test_start_uses_only_the_exact_reviewed_text_once(ui, monkeypatch):
    local = Mock(return_value={"model": "small:1b"})
    monkeypatch.setattr(share, "facts", local)
    draft = dict(open=True, consent=True, model="small:1b", document="Slik virker det.",
                 approved=[dict(question="Test?", answer='Svar."\nopen = false')])
    code, review = ui.request("/review", {"draft": draft})
    assert code == 200 and review["ticket"] and review["document"] == draft["document"]
    cfg = tomllib.loads(review["config"])
    assert cfg["open"] and cfg["home"] == "vert" and cfg["knowledge"]["docs"]["sources"] == ["faq.md"]
    assert cfg["faq"][0]["answer"] == draft["approved"][0]["answer"]
    assert not ui.session.mock_calls
    confirm = {"confirm": review["ticket"]}
    assert ui.request("/start", confirm) == (200, {"running": True})
    assert ui.request("/start", confirm)[0] == 400
    ui.session.start.assert_called_once_with(review["config"], review["document"])


def test_old_review_wrong_ticket_and_failed_start_require_a_new_review(ui):
    def review():
        status, result = ui.request("/review", {"draft": PUBLIC})
        assert status == 200
        return {"confirm": result["ticket"]}

    first, second = review(), review()
    assert first != second
    assert ui.request("/start", first)[0] == 400
    assert ui.request("/start", second)[0] == 400
    third = review()
    assert ui.request("/review", {"draft": dict(PUBLIC, consent=False)})[0] == 400
    assert ui.request("/start", third)[0] == 400
    ui.session.start.assert_not_called()
    fourth = review()
    ui.session.start.side_effect = RuntimeError("private process details")
    code, body = ui.request("/start", fourth)
    assert code == 500 and "private process details" not in body["error"]
    assert ui.request("/start", fourth)[0] == 400
    ui.session.start.assert_called_once()


@pytest.mark.parametrize("accepted", [True, False])
def test_review_finishes_before_client_receives_reply(ui, monkeypatch, accepted):
    # Hold the serving thread after the client has read the reply. The next
    # click must not get a spurious 429 while the first connection closes.
    sent, release = threading.Event(), threading.Event()
    original = share_ui._Handler._json

    def pause_after_send(handler, status, body):
        original(handler, status, body)
        if handler.path == "/review" and not sent.is_set():
            sent.set()
            release.wait(5)

    monkeypatch.setattr(share_ui._Handler, "_json", pause_after_send)
    try:
        code, _ = ui.request("/review", {"draft": dict(PUBLIC, consent=accepted)})
        assert code == (200 if accepted else 400)
        assert sent.wait(2)
        assert ui.request("/review", {"draft": PUBLIC})[0] == 200
    finally:
        release.set()


def test_stopping_invalidates_unspent_confirmation(ui):
    _, review = ui.request("/review", {"draft": PUBLIC})
    assert ui.request("/stop")[0] == 200
    assert ui.request("/start", {"confirm": review["ticket"]})[0] == 400
    ui.session.start.assert_not_called()


def test_status_and_stop_work_while_a_preview_is_busy(ui, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def preview(*args):
        entered.set()
        assert release.wait(5)
        return {"source": "faq", "answer": "Gratis."}

    monkeypatch.setattr(share, "preview", preview)
    query = {"draft": FAQ, "question": "Pris?"}
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(ui.request, "/preview", query)
        try:
            assert entered.wait(3)
            assert ui.request("/preview", query)[0] == 429
            assert ui.request("/review", {"draft": PUBLIC})[0] == 429
            assert ui.request("/status") == (200, {"running": False})
            assert ui.request("/stop") == (200, {"running": False})
        finally:
            release.set()
        assert pending.result()[0] == 200
    ui.session.status.assert_called_once_with()
    ui.session.stop.assert_called_once_with()
    ui.session.start.assert_not_called()

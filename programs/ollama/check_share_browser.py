"""Optional local acceptance tests: install this wheel, Playwright and Chromium or set CHROME_PATH."""

import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from aamio.crypto import Keys, hash_prefix
from aamio_ollama import client, config, faq, share, share_ui
from aamio_ollama.share_session import Session


class LocalWizard(unittest.TestCase):
    language = "nb"

    @classmethod
    def setUpClass(cls):
        engine = cls.enterClassContext(sync_playwright())
        cls.browser = engine.chromium.launch(headless=True, executable_path=os.getenv("CHROME_PATH") or None)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.session = Session(self.work)
        self.identity = Keys.generate().public
        self.starts = []

        def start(content, document):
            path = self.work / "partner.toml"
            path.write_text(content, encoding="utf-8")
            if document:
                (self.work / "faq.md").write_text(document, encoding="utf-8")
            cfg = config.load(str(path))
            self.starts.append(cfg)
            self.status.update(state="running", key=self.identity, running=True, open=cfg.open, config=str(path),
                               url=client.poke_url(self.identity) if cfg.open else "")
            return self.status

        def stop():
            self.status.update(state="stopped", running=False)
            return self.status

        def facts(name, *, port=11434):
            self.assertEqual(port, 11434)
            return {"model": name, "family": "test", "parameters": "4B", "digest": "b" * 64}

        self.status = self.session.status()
        self.session.start = start
        self.session.stop = stop
        self.session.status = lambda: self.status
        self.enterContext(patch.object(share, "installed", return_value=["test:1b", "test:4b"]))
        self.enterContext(patch.object(share, "facts", side_effect=facts))
        self.server = self.enterContext(share_ui._Server(self.session, lang=self.language))
        thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.shutdown)
        self.origin = self.server.origin
        self.context = self.browser.new_context(accept_downloads=True, service_workers="block", locale="nb-NO")
        self.addCleanup(self.context.close)
        self.errors = []
        self.requests = []

        def route(r):
            if r.request.url.startswith(self.origin + "/"):
                if r.request.method == "POST":
                    self.requests.append((r.request.url[len(self.origin):], r.request.headers.get("x-aamio-language")))
                r.continue_()
            else:
                self.errors.append("unexpected network request")
                r.abort()

        self.context.route("**/*", route)
        self.p = self.context.new_page()
        self.p.set_default_timeout(5000)
        self.p.on("pageerror", lambda e: self.errors.append(str(e)))
        self.p.goto(self.origin + "/#" + self.server.token)
        self.find = self.p.locator
        expect(self.find("#modelChoices button")).to_have_count(2)

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def fits(self):
        self.assertTrue(self.p.evaluate("document.documentElement.scrollWidth <= innerWidth"))


class BrowserTests(LocalWizard):
    def test_only_faq_on_phone_and_stop_after_reload(self):
        p = self.p
        p.set_viewport_size({"width": 320, "height": 690})
        p.check("#only")
        self.fits()
        p.click("#next1")
        p.click("#next2")
        expect(self.find("#s2")).to_be_visible()
        p.click("#example")
        self.fits()
        p.click("#try")
        expect(self.find("#answer")).to_contain_text("240")
        p.fill(".entryA", "<b>315 kr</b>")
        expect(self.find("#answer")).to_be_empty()
        p.click("#try")
        expect(self.find("#answer")).to_have_text("<b>315 kr</b>")
        self.assertFalse(self.find("#answer b").count())
        p.fill("#question", "Hvem eier butikken?")
        p.click("#try")
        expect(self.find("#responseTitle")).to_have_text("Ingen treff")
        p.click("#next2")
        p.check("[name=access][value=open]")
        p.click("#next3")
        expect(self.find("#s3")).to_be_visible()
        p.check("#consent")
        p.click("#next3")
        expect(self.find("#s4")).to_be_visible()
        self.assertFalse(self.starts)
        self.fits()
        p.click("#start")
        expect(self.find("#invite")).to_contain_text(client.poke_url(self.identity))
        self.assertTrue(self.starts[0].faq_only)
        self.assertEqual(self.starts[0].poke_greeting, "no comment")
        self.fits()
        p.reload()
        expect(self.find("#invite")).to_contain_text(self.identity)
        p.click("#stop")
        expect(self.find("#again")).to_be_visible()
        expect(self.find("#invite")).to_be_hidden()
        self.assertEqual(len(self.starts), 1)

    def test_automatic_selection_private_quota_and_export(self):
        p = self.p
        self.find("#modelChoices button").first.click()
        p.check("#auto")
        p.fill("#second", "test:4b")
        p.click("#transparency summary")
        expect(self.find("#localData")).to_contain_text("4B")
        p.check("#shareFacts")
        p.fill("#maker", 'Kilde "test"')
        p.click("#next1")
        p.click("#documentBox summary")
        p.fill("#faq", "# Tittel\nRegelen er ny.")
        p.click("#next2")
        p.fill("#key", "kort")
        p.click("#next3")
        expect(self.find("#s3")).to_be_visible()
        key = Keys.generate().public
        p.fill("#key", key)
        p.check("#meter")
        p.click("#next3")
        expect(self.find("#s4")).to_be_visible()
        self.assertFalse(self.starts)
        p.click("#s4 summary")
        with p.expect_download() as pending:
            p.click("#downloadConfig")
        path = self.work / "preview.toml"
        pending.value.save_as(path)
        cfg = config.load(str(path))
        self.assertEqual(cfg.allowed_keys, (key,))
        self.assertEqual(cfg.customers[0].models, ("test:1b", "test:4b"))
        self.assertEqual(cfg.router.long_question_chars, 240)
        self.assertEqual(len(cfg.active_knowledge), 1)
        self.assertTrue(cfg.model_info and not cfg.open and cfg.receipts)
        p.click("#start")
        expect(self.find("#invite")).to_contain_text(self.identity)
        self.assertNotIn("My bot", self.find("#invite").inner_text())
        self.assertEqual(self.starts[0].model, "test:1b")

    def test_public_disclosure_and_model_change(self):
        p = self.p
        self.find("#modelChoices button").first.click()
        p.click("#transparency summary")
        p.check("#shareFacts")
        p.fill("#base", "Old")
        p.fill("#model", "test:4b")
        expect(self.find("#shareFacts")).not_to_be_checked()
        expect(self.find("#base")).to_have_value("")
        p.check("#shareFacts")
        p.fill("#maker", "Example")
        p.click("#next1")
        p.click("#next2")
        p.check("[name=access][value=open]")
        p.check("#consent")
        p.click("#next3")
        p.click("#start")
        expect(self.find("#invite")).to_contain_text(self.identity)
        info = json.loads(self.starts[0].poke_greeting.removeprefix("aamio-model/1 "))
        self.assertEqual(info["maker"], "Example")
        self.assertNotIn("base", info)
        self.assertEqual(info["model"], "test:4b")
        self.assertEqual(info["digest"], "b" * 64)

    def test_switch_during_review_keeps_the_draft_but_requires_new_consent(self):
        p = self.p
        expect(self.find("#language")).to_have_value("nb")
        p.check("#only")
        p.click("#next1")
        p.click("#add")
        p.fill(".entryQ", "Spørsmål")
        p.fill(".entryA", "Ikke oppgitt")
        p.fill(".entryAliases", "Pris?\nCost?")
        p.fill("#question", "Hvor bor du?")
        p.click("#try")
        expect(self.find("#answer")).to_have_text(faq.MISSING)
        p.click("#next2")
        p.check("[name=access][value=open]")
        p.check("#consent")
        p.click("#next3")
        expect(self.find("#s4")).to_be_visible()
        p.select_option("#language", "en")
        expect(self.find("#s3")).to_be_visible()
        expect(self.find("#consent")).not_to_be_checked()
        expect(self.find("#toml")).to_be_empty()
        expect(self.find("#response")).to_be_hidden()
        expect(self.find("#question")).to_have_value("Hvor bor du?")
        expect(self.find(".entryQ")).to_have_value("Spørsmål")
        expect(self.find(".entryA")).to_have_value("Ikke oppgitt")
        expect(self.find(".entryAliases")).to_have_value("Pris?\nCost?")
        expect(self.find(".remove")).to_have_text("Remove")
        p.click("#next3")
        expect(self.find("#issue")).to_contain_text("Confirm open access")
        p.click("#try")
        expect(self.find("#answer")).to_have_text(faq.MISSING_EN)
        p.check("#consent")
        p.click("#next3")
        expect(self.find("#s4")).to_be_visible()
        self.assertFalse(self.starts)
        p.click("#start")
        expect(self.find("#invite")).to_contain_text(self.identity)
        self.assertEqual(self.starts[0].faq_language, "en")
        self.assertEqual(self.starts[0].faq[0].answer, "Ikke oppgitt")
        self.assertIn(("/review", "nb"), self.requests)
        self.assertIn(("/review", "en"), self.requests)
        self.assertIn(("/start", "en"), self.requests)


class EnglishBrowserTests(LocalWizard):
    language = "en"

    def test_english_phone_faq_invitation_and_running_language_switch(self):
        p = self.p
        p.set_viewport_size({"width": 320, "height": 690})
        expect(self.find("html")).to_have_attribute("lang", "en")
        expect(self.find("#language")).to_have_value("en")
        expect(self.find("h1")).to_have_text("Share a local model")
        expect(self.find("#question")).to_have_value("What is 14 plus 19? Reply with the number only.")
        expect(self.find("#badge")).to_have_text("No active share")
        expect(self.find("#model")).to_have_attribute("placeholder", "For example, gemma3:1b")
        p.click("#next1")
        expect(self.find("#issue")).to_contain_text("Choose an installed")
        self.fits()
        p.check("#only")
        p.click("#next1")
        p.click("#next2")
        expect(self.find("#issue")).to_contain_text("Add at least one approved answer")
        expect(self.find("#miss")).to_contain_text(faq.MISSING_EN)
        p.click("#example")
        p.click("#try")
        expect(self.find("#responseTitle")).to_have_text("Approved answer")
        expect(self.find("#answer")).to_contain_text("NOK 240")
        p.fill("#question", "Any discounts?")
        p.click("#try")
        expect(self.find("#responseTitle")).to_have_text("No match")
        expect(self.find("#answer")).to_have_text(faq.MISSING_EN)
        self.fits()
        p.click("#next2")
        p.check("[name=access][value=open]")
        expect(self.find("#s3")).to_contain_text("Anyone with the contact link")
        self.fits()
        p.check("#consent")
        p.click("#next3")
        expect(self.find("#start")).to_have_text("Start open sharing")
        self.fits()
        self.assertFalse(self.starts)
        p.click("#start")
        url = f"https://aisense.no/try-aamio#ask-a-model&to={hash_prefix(self.identity)}&key={self.identity}"
        expect(self.find("#invite")).to_contain_text(url)
        expect(self.find("#invite")).to_contain_text(client.poke_url(self.identity))
        expect(self.find("#invite")).to_contain_text("Check the key with me")
        self.assertEqual(self.starts[0].faq_language, "en")
        self.assertEqual({lang for _, lang in self.requests}, {"en"})
        self.fits()
        p.select_option("#language", "nb")
        expect(self.find("#invite")).to_contain_text("Sjekk nøkkelen med meg")
        expect(self.find("#invite")).to_contain_text(url)
        self.assertEqual(self.starts[0].faq_language, "en")
        p.reload()
        expect(self.find("#invite")).to_contain_text(url)
        p.click("#stop")
        expect(self.find("#current")).to_have_text("Sharing has stopped")
        expect(self.find("#invite")).to_be_hidden()
        p.select_option("#language", "nb")
        p.click("#again")
        expect(self.find("#modelChoices button")).to_have_count(2)
        expect(self.find("#s1")).to_be_visible()
        expect(self.find("#language")).to_have_value("nb")
        expect(self.find("#only")).not_to_be_checked()
        expect(self.find("#consent")).not_to_be_checked()
        expect(self.find("#invite")).to_be_empty()
        expect(self.find(".entryQ")).to_have_count(0)
        self.assertEqual(len(self.starts), 1)

    def test_private_invitation_never_opens_try_and_preserves_model_details(self):
        p = self.p
        self.find("#modelChoices button").first.click()
        p.click("#transparency summary")
        expect(self.find("#localData")).to_contain_text("Parameters")
        p.check("#shareFacts")
        p.fill("#maker", "Ola Ødegaard")
        p.select_option("#origin", label="Fine-tuned")
        p.select_option("#language", "nb")
        expect(self.find("#maker")).to_have_value("Ola Ødegaard")
        expect(self.find("#origin")).to_have_value("Finjustert")
        p.select_option("#language", "en")
        expect(self.find("#origin")).to_have_value("Fine-tuned")
        expect(self.find("#shareFacts")).to_be_checked()
        p.click("#next1")
        p.click("#documentBox summary")
        p.fill("#faq", "# Priser\nSkriv med norske bokstaver.")
        p.click("#next2")
        p.fill("#key", "missing")
        p.click("#next3")
        expect(self.find("#issue")).to_contain_text("43-character public key")
        key = Keys.generate().public
        p.fill("#key", key)
        p.check("#meter")
        p.click("#next3")
        expect(self.find("#start")).to_have_text("Start private sharing")
        expect(self.find("#summary")).to_contain_text("input tokens")
        expect(self.find("#toml")).to_contain_text(faq.MISSING_EN)
        p.click("#start")
        expect(self.find("#invite")).to_contain_text("Check the key with me")
        expect(self.find("#invite")).to_contain_text("aamio --home ./min-terminal partner add modell")
        expect(self.find("#invite")).to_contain_text(self.identity)
        expect(self.find("#invite")).not_to_contain_text("https://")
        self.assertEqual(self.starts[0].allowed_keys, (key,))
        self.assertEqual(self.starts[0].customers[0].key, key)

    def test_custom_board_uses_only_the_public_key(self):
        self.status.update(state="running", key=self.identity, running=True, open=True, url="")
        self.p.reload()
        expect(self.find("#invite")).to_contain_text("agreed aamio service")
        expect(self.find("#invite")).to_contain_text(self.identity)
        expect(self.find("#invite")).not_to_contain_text("https://")
        self.assertFalse(self.starts)

    def test_failed_worker_message_uses_current_language(self):
        # The real session keeps the failure stage and renders text for each status request.
        self.session._info.update(state="failed", error="exited")
        self.session.status = lambda: Session.status(self.session)
        self.p.reload()
        expect(self.find("#running")).to_contain_text("Sharing stopped unexpectedly")
        self.p.select_option("#language", "nb")
        expect(self.find("#running")).to_contain_text("Delingen stoppet uventet")
        self.p.click("#again")
        expect(self.find("#modelChoices button")).to_have_count(2)
        expect(self.find("#s1")).to_be_visible()
        expect(self.find("#language")).to_have_value("nb")
        self.assertFalse(self.starts)

    def test_new_setup_cannot_hide_a_share_started_elsewhere(self):
        self.status.update(state="stopped", running=False)
        self.p.reload()
        expect(self.find("#again")).to_be_visible()
        self.status.update(state="running", key=self.identity, running=True, open=True,
                           url=client.poke_url(self.identity))
        self.p.click("#again")
        expect(self.find("#stop")).to_be_visible()
        expect(self.find("#invite")).to_contain_text(self.identity)
        self.p.select_option("#language", "nb")
        expect(self.find("#invite")).to_contain_text(self.identity)
        expect(self.find("#wizard")).to_be_hidden()
        self.assertFalse(self.starts)

    def test_rejected_ticket_returns_to_access_only_when_idle(self):
        p = self.p
        p.check("#only")
        p.click("#next1")
        p.click("#example")
        p.click("#next2")
        p.check("[name=access][value=open]")
        p.check("#consent")
        p.click("#next3")
        expect(self.find("#s4")).to_be_visible()
        self.server.review = None
        p.click("#start")
        expect(self.find("#s3")).to_be_visible()
        expect(self.find("#issue")).to_contain_text("Review")
        expect(self.find("#consent")).not_to_be_checked()
        expect(self.find("#toml")).to_be_empty()
        self.assertFalse(self.starts)
        p.check("#consent")
        p.click("#next3")
        p.click("#start")
        expect(self.find("#invite")).to_contain_text(self.identity)
        self.assertEqual(len(self.starts), 1)

    def test_switch_while_preview_is_pending_discards_old_notice(self):
        p = self.p
        p.check("#only")
        p.click("#next1")
        p.click("#example")
        p.fill("#question", "No match?")
        entered, release = threading.Event(), threading.Event()

        def pending(*args):
            entered.set()
            assert release.wait(8)
            return {"source": "missing", "answer": faq.MISSING_EN}

        with patch.object(share, "preview", side_effect=pending):
            try:
                with p.expect_request("**/preview"):
                    p.click("#try")
                expect(self.find("#try")).to_be_disabled()
                p.select_option("#language", "nb")
                self.assertTrue(entered.wait(3))
            finally:
                release.set()
            expect(self.find("#try")).to_be_enabled()
            expect(self.find("#answer")).to_be_empty()
        p.click("#try")
        expect(self.find("#answer")).to_have_text(faq.MISSING)


if __name__ == "__main__":
    unittest.main()

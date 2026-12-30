"""Optional local acceptance tests: install this wheel, Playwright and Chromium or set CHROME_PATH."""

import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from aamio.crypto import Keys
from aamio_ollama import client, config, share, share_ui
from aamio_ollama.share_session import Session


class BrowserTests(unittest.TestCase):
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
        self.server = self.enterContext(share_ui._Server(self.session))
        thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(self.server.shutdown)
        self.origin = self.server.origin
        self.context = self.browser.new_context(accept_downloads=True, service_workers="block", locale="nb-NO")
        self.addCleanup(self.context.close)
        self.errors = []

        def route(r):
            if r.request.url.startswith(self.origin + "/"):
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


if __name__ == "__main__":
    unittest.main()

"""Optional offline integration test with the AAMIO project's own local HTTP test service."""
import json
import hashlib
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
NODE_FIXTURE = """
import { pathToFileURL } from "node:url";
import { resolve } from "node:path";
const base = process.argv[1];
const { FakeAamio } = await import(pathToFileURL(resolve(base, "test/fake-aamio.mjs")));
const { serveFake } = await import(pathToFileURL(resolve(base, "test/serve-fake.mjs")));
// The JS fixture implements board find. Expose watch as batched finds for native poke.
class FileTestService extends FakeAamio {
  async boardAnswer(url, init) {
    if (url.pathname !== "/watch" || init.method !== "POST") return super.boardAnswer(url, init);
    const request = JSON.parse(init.body);
    const places = [];
    for (const filter of request.places) {
      const body = JSON.stringify({...filter, after:request.after || 0});
      const response = super.boardAnswer(new URL("/find", url), {...init, body});
      places.push(await response.json());
    }
    return this.reply(200, {places, next:this.boardSeq, more:false});
  }
}
const fixture = await serveFake({after: () => {}}, new FileTestService({now: Math.floor(Date.now()/1000)}));
console.log(JSON.stringify({AAMIO_HOST:fixture.env.AAMIO_HOST, AAMIO_BOARD:fixture.env.AAMIO_BOARD}));
"""


@unittest.skipUnless(os.environ.get("AAMIO_JS_CHECKOUT"), "AAMIO_JS_CHECKOUT must name the JS checkout with its test dependencies installed")
class Pilot(unittest.TestCase):
    def test_transfer_in_separate_processes(self):
        encoding = {"encoding": "utf-8", "errors": "replace"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", NO_PROXY="127.0.0.1,localhost")
            server = subprocess.Popen(["node", "--input-type=module", "-e", NODE_FIXTURE, env["AAMIO_JS_CHECKOUT"]],
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, **encoding)
            self.addCleanup(self.stop, server)
            addresses = server.stdout.readline()
            if not addresses:
                self.fail(server.stderr.read())
            env.update(json.loads(addresses))
            card, pc, third = root / "card-home", root / "pc-home", root / "third-home"
            peer_python = os.environ.get("AAMIO_FILES_PEER_PYTHON", sys.executable)

            def cli(home, *words):
                python = peer_python if home == pc else sys.executable
                r = subprocess.run([python, "-m", "aamio", "--home", str(home), *words],
                                   env=env, capture_output=True, timeout=40, **encoding)
                self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
                return json.loads(r.stdout)

            a = cli(card, "init")
            b = cli(pc, "init")
            c = cli(third, "init")
            cli(pc, "partner", "add", "card", a["key"])
            cli(card, "partner", "add", "pc", b["key"])
            cli(card, "partner", "add", "third", c["key"])
            cli(third, "partner", "add", "card", a["key"])
            cli(card, "addon", "enable", "files")
            cli(pc, "addon", "enable", "files")
            posted = cli(card, "poke", "send", "--to", "pc", "--text", "Filtest")
            post = posted["post"]["id"]
            cli(pc, "poke", "list")
            answer = cli(pc, "poke", "answer", post, "--text", "Klar")
            address = answer["reply_to"]
            entries = cli(card, "read")["messages"]
            self.assertTrue(any(e.get("verified") and e.get("from_key") == b["key"]
                                and e["body"].get("reply_to") == address for e in entries))
            label = next(ch["label"] for ch in cli(pc, "channel", "list")["channels"] if ch["w"] == address)
            src = root / "måling.bin"
            src.write_bytes(bytes(range(256)) * 64)
            folder = root / "out"
            folder.mkdir()
            # "regel": the owner's rule answers, and the "nei" on the terminal is never read.
            for consent, via_poke in (("nei", True), ("ja", True), ("ja", False), ("regel", False)):
                with self.subTest(consent=consent, via_poke=via_poke):
                    rule = ["--accept-if", "name=" + src.name + ",max-bytes=16384"] if consent == "regel" else []
                    receive = subprocess.Popen([peer_python, "-u", "-m", "aamio_files",
                                                "--channel", label if via_poke else "inbox", "--home", str(pc),
                                                "--timeout", "25", "receive", "card", str(folder), *rule],
                                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                               env=env, **encoding)
                    try:
                        ready = receive.stdout.readline()
                        self.assertIn("Venter", ready, ready)
                        route = ["--reply-to", address] if via_poke else []
                        sent = subprocess.Popen([sys.executable, "-m", "aamio_files", "--home", str(card),
                                                 "--timeout", "25", "send", "pc", str(src), *route],
                                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, **encoding)
                        try:
                            lines = queue.Queue()
                            def read_prompt():
                                for line in receive.stdout:
                                    lines.put(line)
                                    if line.startswith("Mål:"):
                                        break
                                lines.put(None)
                            threading.Thread(target=read_prompt, daemon=True).start()
                            prompt = []
                            while (line := lines.get(timeout=35)) is not None:
                                prompt.append(line)
                            ids = [line.split()[1] for line in prompt if line.startswith("Overføring:")]
                            if not ids:
                                self.fail("Offer did not reach the prompt: " + "".join(prompt) + receive.stderr.read())
                            # C is a real, allowed, independently signing and sealing contact.
                            cli(third, "send", "card", "Vanlig melding fra C")
                            for kind in ("accept", "saved"):
                                frame = {"v":1, "id":ids[0], "sha256":hashlib.sha256(src.read_bytes()).hexdigest(),
                                         "kind":kind}
                                cli(third, "send", "card", "aamio-files " + kind, "--data", json.dumps({"files":frame}))
                            out, err = receive.communicate(("nei" if rule else consent) + "\n", timeout=40)
                            sent_out, sent_err = sent.communicate(timeout=40)
                        finally:
                            self.stop(sent)
                    finally:
                        self.stop(receive)
                    expected = 2 if consent == "nei" else 0
                    self.assertEqual(sent.returncode, expected, sent_out + sent_err + out + err)
                    self.assertEqual(receive.returncode, expected, out + err)
                    if expected == 0:
                        self.assertIn("Mottatt av", sent_out)
                        self.assertEqual((folder / src.name).read_bytes(), src.read_bytes())
                    else:
                        self.assertEqual(list(folder.iterdir()), [])
                    received = cli(card, "read")["messages"]
                    self.assertTrue(any(m.get("from_key") == c["key"] and m["body"].get("text") == "Vanlig melding fra C"
                                        for m in received))
                    self.assertFalse(any(m["body"].get("data", {}).get("files") for m in cli(third, "read")["messages"]))

    @staticmethod
    def stop(process):
        if process.poll() is None:
            process.kill()
        process.communicate()


if __name__ == "__main__":
    unittest.main()

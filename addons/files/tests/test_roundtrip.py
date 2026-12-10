"""Optional offline integration tests: with the AAMIO project's own local HTTP test service, and over the simulated radio."""
import json
import hashlib
import os
from pathlib import Path
import queue
import socket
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


def udp_ports(count):
    """Free UDP ports on 127.0.0.1, held until all are taken so no two are the same."""
    held = []
    try:
        for _ in range(count):
            udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            held.append(udp)
            udp.bind(("127.0.0.1", 0))
        return [udp.getsockname()[1] for udp in held]
    finally:
        for udp in held:
            udp.close()


def sim_radio():
    try:
        import aamio_sim_radio  # noqa: F401
    except ImportError:
        return False
    return True


@unittest.skipUnless(sim_radio(), "aamio-sim-radio must be installed, or on the path with AAMIO_ADDONS naming aamio_sim_radio")
class Radio(unittest.TestCase):
    """Two homes bound to each other over the simulated radio, and no service: nothing here can go over HTTPS."""

    def test_a_file_goes_over_a_transport_and_what_the_medium_cannot_carry_stops_before_the_offer(self):
        encoding = {"encoding": "utf-8", "errors": "replace"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            card, pc = root / "card-home", root / "pc-home"
            ports = dict(zip((card, pc), udp_ports(2)))
            base = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", AAMIO_HOST="http://127.0.0.1:9")

            def env(home, frame=255, rate=4000):
                other = pc if home == card else card
                return dict(base, AAMIO_SIM_PORT=str(ports[home]), AAMIO_SIM_PEERS=str(ports[other]),
                            AAMIO_SIM_MAX_FRAME=str(frame), AAMIO_SIM_RATE=str(rate))

            def cli(home, *words):
                r = subprocess.run([sys.executable, "-m", "aamio", "--home", str(home), *words],
                                   env=env(home), capture_output=True, timeout=120, **encoding)
                self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
                return json.loads(r.stdout)

            def transfer(home, *words, **radio):
                return subprocess.Popen([sys.executable, "-u", "-m", "aamio_files", "--home", str(home), "--timeout", "60", *words],
                                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        env=env(home, **radio), **encoding)

            a, b = cli(card, "whoami"), cli(pc, "whoami")
            cli(card, "partner", "add", "pc", b["key"])
            cli(pc, "partner", "add", "card", a["key"])
            for home, partner in ((card, "pc"), (pc, "card")):
                cli(home, "addon", "enable", "files")
                cli(home, "transport", "bind", partner, "sim-radio")
            src = root / "stor.bin"
            src.write_bytes(bytes(range(256)) * 64)
            folder = root / "out"
            folder.mkdir()

            receive = transfer(pc, "receive", "card", str(folder), "--accept-if", "name=stor.bin,max-bytes=16384")
            try:
                ready = receive.stdout.readline()
                self.assertIn("Venter", ready, ready)
                # A message of another kind from the same partner, over the same radio, while the receiver holds it.
                self.assertEqual(cli(card, "send", "pc", "vanlig melding over radio")["status"], "confirmed")
                sent = transfer(card, "send", "pc", str(src))
                try:
                    sent_out, sent_err = sent.communicate(timeout=240)
                    out, err = receive.communicate(timeout=240)
                finally:
                    Pilot.stop(sent)
            finally:
                Pilot.stop(receive)
            self.assertEqual(sent.returncode, 0, sent_out + sent_err + out + err)
            self.assertEqual(receive.returncode, 0, out + err)
            self.assertIn("sim-radio", sent_out)
            self.assertIn("Mottatt av", sent_out)
            self.assertEqual((folder / "stor.bin").read_bytes(), src.read_bytes())
            # The time said is the frames' own at the radio's rate, 22 kB at 4000 bytes a second, and not the wait for
            # a send, which is some 25 seconds there; and the receiver stayed until the sender had its last word.
            self.assertRegex(sent_out, r"rammene bruker minst [5-7] s på mediet")
            self.assertIn("card har kvittert for beskjeden om at fila er lagret.", out)
            self.assertEqual(err.strip(), "", "nothing was turned away or sent again on a medium that loses nothing")
            self.assertEqual(sent_err.strip(), "")
            left = cli(pc, "read")["messages"]
            self.assertEqual([m["body"].get("text") for m in left], ["vanlig melding over radio"])

            # Frames as small as Zigbee's: the file does not fit one message there, and nothing is sent.
            small = transfer(card, "send", "pc", str(src), frame=64)
            out, err = small.communicate(timeout=120)
            self.assertEqual(small.returncode, 2, out + err)
            self.assertIn("for stor", err)
            # A slow medium, and the owner allows a minute: stopped before the offer too.
            slow = transfer(card, "send", "pc", str(src), "--max-seconds", "60", rate=100)
            out, err = slow.communicate(timeout=120)
            self.assertEqual(slow.returncode, 2, out + err)
            self.assertIn("--max-seconds", err)
            self.assertRegex(err, r"Rammene bruker minst 2[0-9][0-9] s over sim-radio")
            self.assertEqual(cli(pc, "read")["messages"], [], "nothing came of the two that stopped")


if __name__ == "__main__":
    unittest.main()

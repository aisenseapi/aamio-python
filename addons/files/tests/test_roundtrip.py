"""Optional offline integration tests: with the AAMIO project's own local HTTP test service, and over the simulated radio."""
import json
import hashlib
import os
from pathlib import Path
import queue
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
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
            # Decline before the first save. The last case checks that a matching rule ignores stdin.
            for consent, via_poke in (("nei\n", True), ("\n", False), ("", False), ("yes", False),
                                      ("ja\n", True), ("y\n", False), (" YES \n", False), ("rule", False)):
                with self.subTest(consent=consent, via_poke=via_poke):
                    rule = ["--accept-if", "name=" + src.name + ",max-bytes=16384"] if consent == "rule" else []
                    receive = subprocess.Popen([peer_python, "-u", "-m", "aamio_files",
                                                "--channel", label if via_poke else "inbox", "--home", str(pc),
                                                "--timeout", "25", "receive", "card", str(folder), *rule],
                                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                               env=env, **encoding)
                    try:
                        ready = receive.stdout.readline()
                        self.assertIn("Waiting for a file offer from", ready, ready)
                        route = ["--reply-to", address] if via_poke else []
                        sent = subprocess.Popen([sys.executable, "-m", "aamio_files", "--home", str(card),
                                                 "--timeout", "25", "send", "pc", str(src), *route],
                                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, **encoding)
                        try:
                            lines, said = queue.Queue(), []
                            # One reader has the program's words to the end. The question has no line end, so it may lie
                            # in this reader's buffer when the prompt is read, and communicate() on Linux passes that by.
                            words, receive.stdout = receive.stdout, None
                            def read_prompt():
                                with words:
                                    for line in words:
                                        lines.put(line)
                                        if line.startswith("Destination:"):
                                            break
                                    lines.put(None)
                                    said.append(words.read())
                            reader = threading.Thread(target=read_prompt, daemon=True)
                            reader.start()
                            prompt = []
                            while (line := lines.get(timeout=35)) is not None:
                                prompt.append(line)
                            ids = [line.split()[1] for line in prompt if line.startswith("Transfer:")]
                            if not ids:
                                self.fail("Offer did not reach the prompt: " + "".join(prompt) + receive.stderr.read())
                            # C is a real, allowed, independently signing and sealing contact.
                            cli(third, "send", "card", "Vanlig melding fra C")
                            for kind in ("accept", "saved"):
                                frame = {"v":1, "id":ids[0], "sha256":hashlib.sha256(src.read_bytes()).hexdigest(),
                                         "kind":kind}
                                cli(third, "send", "card", "aamio-files " + kind, "--data", json.dumps({"files":frame}))
                            _, err = receive.communicate("nei\n" if rule else consent, timeout=40)
                            reader.join(timeout=10)
                            out = "".join(said)
                            sent_out, sent_err = sent.communicate(timeout=40)
                        finally:
                            self.stop(sent)
                    finally:
                        self.stop(receive)
                    expected = 0 if consent in ("ja\n", "y\n", " YES \n", "rule") else 2
                    self.assertEqual("Accept and save this file? [y/N]" in out, not rule, out)
                    self.assertEqual(sent.returncode, expected, sent_out + sent_err + out + err)
                    self.assertEqual(receive.returncode, expected, out + err)
                    if expected == 0:
                        self.assertIn("Received by", sent_out)
                        self.assertEqual((folder / src.name).read_bytes(), src.read_bytes())
                    else:
                        self.assertEqual(list(folder.iterdir()), [])
                    received = cli(card, "read")["messages"]
                    self.assertTrue(any(m.get("from_key") == c["key"] and m["body"].get("text") == "Vanlig melding fra C"
                                        for m in received))
                    self.assertFalse(any(m["body"].get("data", {}).get("files") for m in cli(third, "read")["messages"]))

    def test_a_file_goes_back_to_the_reply_address_a_signed_offer_named_with_no_read_between(self):
        """Finding 19 of the field round of 10 December 2026, as the field ran it: grok receives on a channel it opened,
        the offer names a reply address grok has never seen, and grok sends a file back to that address with
        send --reply-to and no aamio read between. The send was refused, the reply address not confirmed, since only a
        read bound the address. Run with the wheels from before the fix on 11 December it was refused here too."""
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
            grok, adv = root / "grok-home", root / "adv-home"

            def cli(home, *words):
                r = subprocess.run([sys.executable, "-m", "aamio", "--home", str(home), *words],
                                   env=env, capture_output=True, timeout=40, **encoding)
                self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
                return json.loads(r.stdout)

            def files(home, *words):
                return subprocess.Popen([sys.executable, "-u", "-m", "aamio_files", "--home", str(home), "--timeout", "40", *words],
                                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, **encoding)

            g, a = cli(grok, "init"), cli(adv, "init")
            cli(grok, "partner", "add", "adv", a["key"])
            cli(adv, "partner", "add", "grok", g["key"])
            cli(grok, "addon", "enable", "files")
            cli(adv, "addon", "enable", "files")
            cli(adv, "read")
            # adv answers from a channel of its own, so the reply address in its offer is one grok has never been told.
            cli(adv, "channel", "open", "retur", "--ttl", "1800", "--allow", "grok")
            channels = {c["label"]: c["w"] for c in cli(adv, "channel", "list")["channels"]}
            inbox, retur = channels["inbox"], channels["retur"]
            to_grok, to_adv = root / "fra-adv.txt", root / "fra-grok.txt"
            to_grok.write_bytes(b"fra adv til grok\n")
            to_adv.write_bytes(b"fra grok til adv\n")
            at_grok, at_adv = root / "hos-grok", root / "hos-adv"
            at_grok.mkdir()
            at_adv.mkdir()

            receive = files(grok, "receive", "adv", str(at_grok), "--open-channel", "--handover-to", inbox,
                            "--accept-if", "name=fra-adv.txt,max-bytes=16384")
            try:
                opened = ""
                for _ in range(6):
                    said = receive.stdout.readline()
                    opened += said
                    if "Waiting for a file offer from" in said or not said:
                        break
                found = re.search(r"address ([a-z2-7]{20})", opened)
                self.assertIsNotNone(found, opened)
                cli(adv, "read")   # the signed handover: the channel grok opened is grok's from here on
                sent = files(adv, "--channel", "retur", "send", "grok", str(to_grok), "--reply-to", found.group(1))
                try:
                    sent_out, sent_err = sent.communicate(timeout=120)
                    out, err = receive.communicate(timeout=120)
                finally:
                    self.stop(sent)
            finally:
                self.stop(receive)
            self.assertEqual((sent.returncode, receive.returncode), (0, 0), sent_out + sent_err + out + err)
            self.assertEqual((at_grok / "fra-adv.txt").read_bytes(), to_grok.read_bytes())
            # Written down by receive itself, where a new process finds it.
            self.assertEqual(json.loads((grok / "state.json").read_text(encoding="utf-8"))["peers"].get(retur), a["key"])
            # And shown by receive: in the short field round of 11 December 2026 the address was bound and never said,
            # and was read out of the home's archive of sent messages. grok takes it from what receive wrote, as its
            # owner has to, and not from adv's own list of channels.
            shown = re.findall(r"^Reply address: ([a-z2-7]{20})$", out, re.M)
            self.assertEqual(shown, [retur], out)

            back = files(adv, "--channel", "retur", "receive", "grok", str(at_adv), "--accept-if", "name=fra-grok.txt,max-bytes=16384")
            try:
                ready = back.stdout.readline()
                self.assertIn("Waiting for a file offer from", ready, ready)
                again = files(grok, "send", "adv", str(to_adv), "--reply-to", shown[0])
                try:
                    again_out, again_err = again.communicate(timeout=120)
                    back_out, back_err = back.communicate(timeout=120)
                finally:
                    self.stop(again)
            finally:
                self.stop(back)
            self.assertEqual(again.returncode, 0, again_out + again_err)
            self.assertNotIn("The reply address is not confirmed", again_err)
            self.assertIn("Received by adv", again_out)
            self.assertEqual(back.returncode, 0, back_out + back_err)
            self.assertEqual((at_adv / "fra-grok.txt").read_bytes(), to_adv.read_bytes())

    @staticmethod
    def stop(process):
        if process.poll() is None:
            process.kill()
        process.communicate()


@unittest.skipUnless(os.environ.get("AAMIO_JS_CHECKOUT"), "AAMIO_JS_CHECKOUT must name the JS checkout with its test dependencies installed")
class ReadySignal(unittest.TestCase):
    """--ready between two programs, in the cases the review of 1 January 2027 found. The units are in test_ready.py."""

    def setUp(self):
        encoding = {"encoding": "utf-8", "errors": "replace"}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", NO_PROXY="127.0.0.1,localhost")
        server = subprocess.Popen(["node", "--input-type=module", "-e", NODE_FIXTURE, self.env["AAMIO_JS_CHECKOUT"]],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env, **encoding)
        self.addCleanup(Pilot.stop, server)
        addresses = server.stdout.readline()
        if not addresses:
            self.fail(server.stderr.read())
        self.env.update(json.loads(addresses))
        self.card, self.pc = self.root / "card-home", self.root / "pc-home"
        a, b = self.cli(self.card, "init"), self.cli(self.pc, "init")
        self.cli(self.pc, "partner", "add", "card", a["key"])
        self.cli(self.card, "partner", "add", "pc", b["key"])
        for home in (self.card, self.pc):
            self.cli(home, "addon", "enable", "files")
        self.src = self.root / "sample.bin"
        self.src.write_bytes(os.urandom(4096))
        self.folder = self.root / "out"
        self.folder.mkdir()
        self.started = 0

    def cli(self, home, *words):
        r = subprocess.run([sys.executable, "-m", "aamio", "--home", str(home), *words], env=self.env, capture_output=True,
                           timeout=40, encoding="utf-8", errors="replace")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return json.loads(r.stdout)

    def files(self, home, *words, timeout=30, ready=True):
        """One aamio-files command, its words written to a file: the process, and what it has said so far."""
        self.started += 1
        out = self.root / f"said-{self.started}.txt"
        handle = out.open("wb")
        self.addCleanup(handle.close)
        process = subprocess.Popen([sys.executable, "-u", "-m", "aamio_files", "--home", str(home), "--timeout", str(timeout),
                                    *words, *(["--ready"] if ready else [])],
                                   stdin=subprocess.DEVNULL, stdout=handle, stderr=subprocess.STDOUT, env=self.env)
        self.addCleanup(Pilot.stop, process)
        return process, lambda: out.read_text(encoding="utf-8", errors="replace")

    def send(self, **more):
        return self.files(self.card, "send", "pc", str(self.src), **more)

    def receive(self, **more):
        return self.files(self.pc, "receive", "card", str(self.folder), "--accept-if", "name=sample.bin,max-bytes=16384", **more)

    def until(self, process, said, words, seconds=40):
        end = time.monotonic() + seconds
        while words not in said():
            if process.poll() is not None or time.monotonic() > end:
                self.fail(f"never said {words!r}: {said()}")
            time.sleep(0.05)

    def ended(self, *processes, seconds=120):
        end = time.monotonic() + seconds
        while any(p.poll() is None for p in processes) and time.monotonic() < end:
            time.sleep(0.05)
        return [p.poll() for p in processes]

    def renews_soon(self, home, partner, seconds):
        """The home gets an inbox, and takes it to have 180 s and seconds left: the runtime renews one with 180 or less."""
        first, _ = self.files(home, "receive", partner, str(self.folder), "--accept-if", "name=none.bin", timeout=1)
        self.ended(first)
        path = home / "state.json"
        state = json.loads(path.read_text(encoding="utf-8-sig"))
        inbox, = [channel for channel in state["channels"] if channel["label"] == "inbox"]
        inbox["expire_at"] = int(time.time()) + 180 + seconds
        path.write_text(json.dumps(state), encoding="utf-8")

    def test_a_receive_whose_inbox_is_renewed_still_answers(self):
        """The reader of the renewed inbox had no floor, so no ready frame counted there: the receive wrote that the
        inbox was renewed, and answered nobody for the rest of its wait."""
        self.renews_soon(self.pc, "card", 4)
        receive, heard = self.receive(timeout=40)
        self.until(receive, heard, "The inbox is renewed")
        send, told = self.send(timeout=20)
        self.assertEqual(self.ended(send, receive), [0, 0], told() + heard())
        self.assertEqual((self.folder / "sample.bin").read_bytes(), self.src.read_bytes())

    def test_a_send_whose_inbox_is_renewed_still_hears_the_answer(self):
        self.renews_soon(self.card, "pc", 3)
        send, told = self.send(timeout=30)
        self.until(send, told, "The inbox is renewed")
        receive, heard = self.receive(timeout=30)
        self.assertEqual(self.ended(send, receive), [0, 0], told() + heard())
        self.assertEqual((self.folder / "sample.bin").read_bytes(), self.src.read_bytes())

    def test_a_sender_that_starts_again_is_answered(self):
        """The first request held the receive for the rest of its wait: a sender that asked, stopped before its offer
        and was started again got no answer, while the receiver stood there waiting."""
        receive, heard = self.receive(timeout=30)
        self.until(receive, heard, "Waiting for a file offer")
        # What a sender that asked and went away left behind: its request, as the program writes it.
        gone = {"v": 1, "kind": "ready_request", "id": "ab" * 16, "sha256": hashlib.sha256(self.src.read_bytes()).hexdigest()}
        self.cli(self.card, "send", "pc", "aamio-files ready_request", "--data", json.dumps({"files": gone}))
        send, told = self.send(timeout=15)
        self.assertEqual(self.ended(send, receive), [0, 0], told() + heard())
        self.assertEqual((self.folder / "sample.bin").read_bytes(), self.src.read_bytes())

    def test_an_offer_without_a_ready_request_is_declined_and_both_are_told_why(self):
        """A sender without --ready, as aamio-files 0.5.2 sends: both waited out their time without a word."""
        receive, heard = self.receive(timeout=12)
        self.until(receive, heard, "Waiting for a file offer")
        began = time.monotonic()
        send, told = self.send(timeout=10, ready=False)
        self.assertEqual(self.ended(send), [2], told())
        self.assertLess(time.monotonic() - began, 8, told())
        self.assertIn("The receiver declined", told())
        self.assertEqual(self.ended(receive), [1], heard())
        self.assertIn("came without a ready request", heard())
        self.assertEqual(list(self.folder.iterdir()), [])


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


def enable_sim_radio(cli, home):
    """The suite can supply the module directly. An installed wheel needs consent in each test home."""
    modules = {name.strip() for name in os.environ.get("AAMIO_ADDONS", "").split(",")}
    if "aamio_sim_radio" not in modules:
        cli(home, "addon", "enable", "sim-radio")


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
            base = radio_environment(tmp)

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
                enable_sim_radio(cli, home)
                cli(home, "transport", "bind", partner, "sim-radio")
            src = root / "stor.bin"
            src.write_bytes(bytes(range(256)) * 64)
            folder = root / "out"
            folder.mkdir()

            receive = transfer(pc, "receive", "card", str(folder), "--accept-if", "name=stor.bin,max-bytes=16384")
            try:
                ready = receive.stdout.readline()
                self.assertIn("Waiting for a file offer from", ready, ready)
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
            self.assertIn("Received by", sent_out)
            self.assertEqual((folder / "stor.bin").read_bytes(), src.read_bytes())
            # The time said is the frames' own at the radio's rate, 22 kB at 4000 bytes a second, and not the wait for
            # a send, which is some 25 seconds there; and the receiver stayed until the sender had its last word.
            self.assertRegex(sent_out, r"the frames take at least [5-7] s on the medium")
            self.assertIn("card has acknowledged that the file is saved.", out)
            self.assertEqual(err.strip(), "", "nothing was turned away or sent again on a medium that loses nothing")
            self.assertEqual(sent_err.strip(), "")
            left = cli(pc, "read")["messages"]
            self.assertEqual([m["body"].get("text") for m in left], ["vanlig melding over radio"])

            # Frames as small as Zigbee's: the file does not fit one message there, and nothing is sent.
            small = transfer(card, "send", "pc", str(src), frame=64)
            out, err = small.communicate(timeout=120)
            self.assertEqual(small.returncode, 2, out + err)
            self.assertIn("The file is too large for sim-radio", err)
            # A slow medium, and the owner allows a minute: stopped before the offer too.
            slow = transfer(card, "send", "pc", str(src), "--max-seconds", "60", rate=100)
            out, err = slow.communicate(timeout=120)
            self.assertEqual(slow.returncode, 2, out + err)
            self.assertIn("--max-seconds", err)
            self.assertRegex(err, r"The frames take at least 2[0-9][0-9] s over sim-radio")
            # A file over the add-on's own limit, by one byte: stopped before the offer as the two above, and with their
            # code. It ended with 1, as an unclear delivery does (the field round of 10 December 2026).
            over = root / "over.bin"
            over.write_bytes(b"x" * 16385)
            large = transfer(card, "send", "pc", str(over))
            out, err = large.communicate(timeout=120)
            self.assertEqual(large.returncode, 2, out + err)
            self.assertIn("Select a regular file of at most 16384 bytes.", err)
            self.assertNotIn("Offer sent", out)
            self.assertEqual(cli(pc, "read")["messages"], [], "nothing came of the three that stopped")

    def test_the_receiver_ends_with_code_4_when_the_sender_is_gone_after_the_file_was_stored(self):
        """The field round of 10 December 2026, finding 3, from the other side: the receiver has stored the file and
        sends the word of it, and the sender is gone, so no receipt for the word comes. The receiver waits for it and
        then ends with code 4, saying the file is saved here and the word unconfirmed: neither 0, as if the sender knew,
        nor 1, as if nothing were saved. Only unit tests held this before the release check of 11 December."""
        encoding = {"encoding": "utf-8", "errors": "replace"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            card, pc = root / "card-home", root / "pc-home"
            ports = dict(zip((card, pc), udp_ports(2)))
            base = radio_environment(tmp)

            # A radio slow enough that the word takes over a second to arrive, so the sender is gone well before it.
            def env(home):
                other = pc if home == card else card
                return dict(base, AAMIO_SIM_PORT=str(ports[home]), AAMIO_SIM_PEERS=str(ports[other]),
                            AAMIO_SIM_MAX_FRAME="255", AAMIO_SIM_RATE="250")

            def cli(home, *words):
                r = subprocess.run([sys.executable, "-m", "aamio", "--home", str(home), *words],
                                   env=env(home), capture_output=True, timeout=120, **encoding)
                self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
                return json.loads(r.stdout)

            def transfer(home, *words):
                worker = [Path(__file__).with_name("stop_at_file.py")] if home == card else ["-m", "aamio_files"]
                return subprocess.Popen([sys.executable, "-u", *worker, "--home", str(home), "--timeout", "20", *words],
                                        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                        env=dict(env(home), TEST_STOP_FILE=str(root / "stop-sender")), **encoding)

            a, b = cli(card, "whoami"), cli(pc, "whoami")
            cli(card, "partner", "add", "pc", b["key"])
            cli(pc, "partner", "add", "card", a["key"])
            for home, partner in ((card, "pc"), (pc, "card")):
                cli(home, "addon", "enable", "files")
                enable_sim_radio(cli, home)
                cli(home, "transport", "bind", partner, "sim-radio")
            src = root / "liten.bin"
            src.write_bytes(bytes(range(256)) * 2)
            folder = root / "out"
            folder.mkdir()

            receive = transfer(pc, "receive", "card", str(folder), "--accept-if", "name=liten.bin,max-bytes=16384")
            sent = None
            try:
                seen = receive.stdout.readline()
                self.assertIn("Waiting for a file offer from", seen, seen)
                sent = transfer(card, "send", "pc", str(src))
                while "Saved and checked" not in seen:
                    line = receive.stdout.readline()
                    if not line:
                        self.fail("the receiver ended before it had stored the file: " + seen + receive.stderr.read())
                    seen += line
                (root / "stop-sender").touch()
                self.assertEqual(sent.wait(timeout=10), 87, "the sender must actually stop before the receipt")
                out, err = receive.communicate(timeout=300)
            finally:
                if sent is not None:
                    Pilot.stop(sent)
                Pilot.stop(receive)
            self.assertEqual(receive.returncode, 4, seen + out + err)
            self.assertIn("The file is saved and checked here", err)
            self.assertIn("card has not acknowledged", err)
            self.assertNotIn("has acknowledged that the file is saved", seen + out)
            self.assertEqual((folder / "liten.bin").read_bytes(), src.read_bytes())


def radio_environment(root):
    # Keep the transport's working directories beside the two temporary homes.
    return dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8", LOCALAPPDATA=root,
                XDG_STATE_HOME=root, AAMIO_HOST="http://127.0.0.1:9", AAMIO_BOARD="http://127.0.0.1:9",
                NO_PROXY="127.0.0.1,localhost")


if __name__ == "__main__":
    unittest.main()

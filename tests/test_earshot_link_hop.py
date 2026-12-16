"""No devices, network sockets, drivers or player binaries. The PCM and carrier packets are real."""
import base64
import contextlib
import hashlib
import json
import os
import queue
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "addons/earshot/src"))
from aamio.carrier import Carrier
from aamio.carry_state import CarryState
from aamio.crypto import Keys
from aamio_earshot import hop, stream
from aamio_earshot_link import playback, transport as link


def configured(method="", mode="audible"):
    with patch.dict(os.environ, {"AAMIO_EARSHOT_METHOD": method, "AAMIO_EARSHOT_MODE": mode,
                                 "AAMIO_EARSHOT_AIR": "1", "AAMIO_EARSHOT_SPEED": "8"}):
        return link.Link()


def b64(frame):
    return base64.urlsafe_b64encode(frame).decode("ascii").rstrip("=")


def send_pcm(sender, raw, cancel=False):
    """Follow Link.speak through Air.play with an in-memory substitute for the UDP socket."""
    air = link.Air.__new__(link.Air)
    air.port, air.peers, air.mute, air.played, air.speed = 1, [2], set(), 0, 8
    air.socket = Mock()
    data, messages = [], []

    def route(piece, address):
        if address[1] == 2:
            data.append(piece[len(link.AIR_MAGIC):])
            if cancel:
                sender.cancel("one")
        return len(piece)

    def say(msg):
        messages.append(msg)
        if msg["t"] == "ready":
            sender.stopping = True

    sender.audio, sender.say, air.socket.sendto = air, say, route
    sender.wait_for_quiet = lambda: None
    sender.given("one")
    sender.sends.put({"id": "one", "frame": b64(raw)})
    clock = Mock()
    clock.monotonic.return_value = 100.
    with patch.object(link, "time", clock):
        sender.speak()
    return data, messages


def receive_pcm(listener, pieces):
    got = []
    listener.audio = Mock(rate=48000)
    listener.reader = listener.reader_type(listener.mode, listener.audio.rate)
    listener.say = got.append
    for piece in pieces:
        listener.heard(piece)
    if listener.let_go:
        raise AssertionError("test lost audio to the queue limit")
    sound = listener.sound

    def read(timeout):
        if sound.empty():
            listener.stopping = True
            raise queue.Empty
        return sound.get_nowait()

    listener.sound = Mock(get=read)
    listener.listen()
    return got


class LinkMethods(unittest.TestCase):
    def test_consistent_manifest_and_choice(self):
        default = configured()
        manifest = json.loads(Path(link.__file__).with_name("aamio-addon.json").read_text("utf8"))
        self.assertIn("AAMIO_EARSHOT_METHOD", manifest["environment"])
        self.assertEqual(default.describe()["version"], manifest["version"])
        self.assertIs(default.reader_type, hop.Reader)
        self.assertEqual(default.describe()["properties"]["rate_up"], round(8 * 128 / hop.duration_seconds(128), 3))
        self.assertIs(configured("fsk").reader_type, stream.Reader)
        self.assertIs(configured(mode="high").reader_type, stream.Reader)
        self.assertIs(configured(mode="ultrasound").reader_type, stream.Reader)
        with self.assertRaisesRegex(ValueError, "audible"):
            configured("hop", mode="high")
        with self.assertRaisesRegex(ValueError, "METHOD"):
            configured("unsupported")

    def _check_window(self, method, tries):
        # A 600-second maximum is enough for two worst-case hop attempts. Never
        # apply the old FSK estimate or mistake simulated speed for real speed.
        with patch.dict(os.environ, {
                "AAMIO_EARSHOT_AIR": "", "AAMIO_EARSHOT_MODE": "audible",
                "AAMIO_EARSHOT_METHOD": method}):
            props = link.Link().describe()["properties"]
            carrier = Carrier(CarryState(Keys.generate()), Mock(properties=props), {}, [])
            self.assertGreater(carrier.handshake_seconds(), 60)
            self.assertLessEqual(carrier.window_for_opens(tries), 600)
            self.assertGreater(carrier.window_for_opens(tries + 1), 600)

    def test_real_time_profile_windows_follow_the_advertised_rate(self):
        self._check_window("hop", 2)

    def test_fsk_windows_follow_the_advertised_rate(self):
        self._check_window("fsk", 3)

    def _check_limit_and_echo(self, method):
        raw = bytes(range(128))
        pieces, messages = send_pcm(configured(method), raw)
        self.assertEqual(messages[0], {"t": "sent", "id": "one"})
        self.assertEqual(messages[1]["credit"], 1)
        self.assertAlmostEqual(sum(map(len, pieces)) / 96000, link.packet_seconds(128, method))
        self.assertEqual(receive_pcm(configured(method), pieces),
                         [{"t": "received", "from": None, "frame": b64(raw)}])
        own = configured(method)
        own.own[hashlib.sha256(raw).digest()] = link.time.monotonic()
        self.assertEqual(receive_pcm(own, pieces), [])

    def test_sound_passes_at_link_limit_and_echo_is_filtered(self):
        self._check_limit_and_echo("hop")

    def test_fsk_sound_passes_at_link_limit_and_echo_is_filtered(self):
        self._check_limit_and_echo("fsk")

    def test_wrong_method_never_claims_receipt(self):
        pieces, _ = send_pcm(configured("fsk"), bytes(range(30)))
        self.assertEqual(receive_pcm(configured("hop"), pieces), [])

    def test_fsk_never_claims_receipt_of_hop(self):
        pieces, _ = send_pcm(configured("hop"), bytes(range(30)))
        self.assertEqual(receive_pcm(configured("fsk"), pieces), [])

    def test_hop_card_limit_does_not_enlarge_link_contract(self):
        raw = bytes(range(129))
        pieces, messages = send_pcm(configured(), raw)
        self.assertEqual(pieces, [])
        self.assertEqual(messages[0]["code"], "too_large")
        pcm = hop.encode(raw)[44:]
        self.assertEqual(receive_pcm(configured(), [pcm[i:i+1920] for i in range(0, len(pcm), 1920)]), [])

    def test_cancel_in_hop_lead_hands_over_no_tone(self):
        pieces, messages = send_pcm(configured(), b"one", cancel=True)
        self.assertTrue(pieces)
        self.assertFalse(any(b"".join(pieces)))
        self.assertEqual(messages[0]["code"], "cancelled")
        self.assertEqual([m["t"] for m in messages], ["error", "ready"])

    def test_encoder_failure_gives_credit_without_success(self):
        with patch.object(hop, "encode", side_effect=ValueError("no audio")):
            pieces, messages = send_pcm(configured(), b"failed")
        self.assertEqual(pieces, [])
        self.assertEqual(messages[0]["code"], "send_failed")
        self.assertEqual(messages[1]["t"], "ready")


class PlayerTests(unittest.TestCase):
    def test_output_selection_is_respected(self):
        device = link.Devices.__new__(link.Devices)
        device.output, device.sd = None, Mock()
        device.sd.RawOutputStream.side_effect = OSError("no output")
        with patch.object(link.sys, "platform", "linux"), patch.object(link, "play_local", return_value=True) as play:
            self.assertTrue(device.play(b"pcm"))
            play.assert_called_once_with(b"pcm", 0, None)
            device.output = 0
            with self.assertRaisesRegex(OSError, "no output"):
                device.play(b"pcm")
            self.assertEqual(play.call_count, 1)

    def test_no_replay_after_portaudio_write_error(self):
        from unittest.mock import MagicMock
        device = link.Devices.__new__(link.Devices)
        device.output, device.sd = None, MagicMock()
        device.sd.RawOutputStream.return_value.__enter__.return_value.write.side_effect = OSError("partial")
        with patch.object(link.sys, "platform", "linux"), patch.object(link, "play_local") as play:
            with self.assertRaisesRegex(OSError, "partial"):
                device.play(b"pcm")
            play.assert_not_called()

    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.proc = Mock()
        self.proc.wait.return_value = 0
        self.proc.poll.return_value = None
        self.sent, self.lead = bytearray(), 48000
        self.packet = bytes(self.lead) + b"\x7f\x20" * 2000
        self.players = stack.enter_context(patch.object(playback.programs, "find", side_effect=lambda k: "/usr/bin/" + k))
        self.launch = stack.enter_context(patch.object(playback.subprocess, "Popen", return_value=self.proc))
        stack.enter_context(patch.object(playback.select, "select", return_value=([], [True], [])))
        self.fake_os = stack.enter_context(patch.object(playback, "os"))
        self.fake_os.write.side_effect = self.write
        timer = stack.enter_context(patch.object(playback, "time"))
        timer.monotonic.return_value = 100

    def write(self, fd, data):
        self.sent.extend(data[:839])  # force unaligned short writes
        return min(len(data), 839)

    def test_player_preserves_every_pcm_byte_and_uses_no_shell(self):
        self.assertTrue(playback.play_local(self.packet, self.lead, lambda: False))
        self.assertEqual(self.sent, self.packet)
        args, kw = self.launch.call_args
        self.assertEqual(args[0], ["/usr/bin/pw-play", "--raw", "--rate=48000",
                                   "--channels=1", "--format=s16", "-"])
        self.assertFalse(kw.get("shell", False))

    def test_cancel_exactly_after_quiet_kills_player_before_first_tone(self):
        self.assertFalse(playback.play_local(self.packet, self.lead, lambda: len(self.sent) >= self.lead))
        self.assertEqual(self.sent, bytes(self.lead))
        self.proc.kill.assert_called_once()

    def test_missing_player_falls_back_only_before_tones(self):
        self.launch.side_effect = [OSError("missing"), OSError("missing"), self.proc]
        self.assertTrue(playback.play_local(self.packet, self.lead, None))
        self.assertEqual([call.args[0][0] for call in self.launch.call_args_list],
                         ["/usr/bin/pw-play", "/usr/bin/paplay", "/usr/bin/aplay"])
        self.assertEqual(self.sent, self.packet)

    def test_nonzero_exit_after_submission_never_replays(self):
        self.proc.wait.return_value = 1
        with self.assertRaisesRegex(OSError, "No automatic replay"):
            playback.play_local(self.packet, self.lead, None)
        self.assertEqual(self.launch.call_count, 1)
        self.assertEqual(self.sent, self.packet)

    def test_deadline_on_stalled_player_stops_it_and_never_replays_audio(self):
        self.proc.wait.side_effect = [playback.subprocess.TimeoutExpired("mock", 1), 0]
        with self.assertRaisesRegex(OSError, "No automatic replay"):
            playback.play_local(self.packet, self.lead, None)
        self.proc.kill.assert_called_once()
        self.assertEqual(self.launch.call_count, 1)


if __name__ == "__main__":
    unittest.main()

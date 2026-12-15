import unittest
from unittest.mock import patch

from aamio import carry
from aamio.crypto import Keys, b64url, unb64url
from aamio_bridge.bridge import Bridge, Link
from aamio_bridge.demo import link_demo
from aamio_bridge.modem import MAX_LINE, Modem, serve


class FixedLink(unittest.TestCase):
    def setUp(self):
        self.now = 10
        self.left, self.right = Keys.generate(), Keys.generate()
        self.hints = [carry.hint(k.public_raw) for k in (self.left, self.right)]
        self.b = self.bridge()

    def bridge(self, **settings):
        return Bridge(*self.hints, left=Link(255, 255, 65578, 60), right=Link(64, 8, 440, 250),
                      expires=200, wall=lambda: self.now, clock=lambda: self.now, **settings)

    def packet(self, *, size=440, to=None, sender=None, mode=carry.SEALED):
        return carry.write(sender or self.left, (to or self.right).public_raw, mode, carry.MESSAGE, 0,
                           b"12345678", 1, 100, bytes(size - 147))

    def put(self, raw, side="left"):
        for frame in carry.split(raw, self.b.links[side].frame_bytes):
            event = self.b.receive(side, frame)
        return event

    def drain(self, side="right"):
        frames = []
        while self.b.queues[side]:
            self.now = max(self.now, self.b.paused_until[side])
            attempt = self.b.transmit(side)
            if attempt is None:
                break
            token, frame = attempt
            frames.append(frame)
            self.b.result(side, token, True)
        return frames

    def test_real_handshake_both_directions_and_signed_end_receipts(self):
        report = link_demo()
        self.assertEqual(report["confirmed_by_endpoints"], 2)
        self.assertEqual(report["events"], {"queued": 10, "handed_over": 10})

    def test_exactly_440_bytes_gets_eight_frames_and_441_gets_none(self):
        self.assertEqual(self.b.links["right"].capacity, 440)
        self.assertEqual(self.b.status()["content_bytes"], 293)
        raw = self.packet()
        self.assertEqual(self.put(raw), "queued")
        frames = self.drain()
        self.assertEqual([len(f) for f in frames], [64] * 8)
        self.assertEqual(carry.reassemble(frames), raw)
        self.assertEqual(self.put(self.packet(size=441)), "route_too_small")
        self.assertEqual(self.drain(), [])
        self.put(self.packet(size=441, sender=self.right, to=self.left), "right")
        self.assertEqual(self.drain("left"), [])

    def test_hint_is_not_authentication(self):
        # A blind bridge has no way to see this edit. The endpoint must refuse it.
        packet = bytearray(self.packet())
        packet[-1] ^= 1
        self.assertEqual(self.put(bytes(packet)), "queued")
        with self.assertRaises(carry.CarryRefused):
            carry.read(carry.reassemble(self.drain()), self.right, [self.left.public_raw])

    def test_wrong_routes_and_bad_layout_emit_nothing(self):
        raw = self.packet()
        self.assertEqual(self.put(self.packet(to=self.left)), "same_side")
        self.assertEqual(self.put(self.packet(to=Keys.generate())), "unknown_route")
        self.assertEqual(self.put(self.packet(mode=carry.READABLE)), "sealed_only")
        self.assertEqual(self.put(b"AMC2" + raw[4:]), "sealed_only")
        self.assertEqual(self.put(raw[:-1]), "bad_length")
        self.assertEqual(self.drain(), [])
        with self.assertRaisesRegex(ValueError, "ambiguous_route"):
            Bridge(self.hints[0], self.hints[0], 200, wall=lambda: 10)

    def test_duplicate_pending_while_sending_and_retry_afterwards(self):
        raw = self.packet()
        self.put(raw)
        self.assertEqual(self.put(raw), "coalesced")
        token, first = self.b.transmit("right")
        self.assertEqual(self.put(raw), "coalesced")
        self.assertIsNone(self.b.transmit("right"))
        self.b.result("right", token, True)
        self.assertEqual(carry.reassemble([first] + self.drain()), raw)
        self.assertEqual(self.put(raw), "queued")

    def test_frame_conflict_and_idle_cleanup(self):
        first, last = carry.split(self.packet(), 255)
        self.b.receive("left", first)
        changed = first[:-1] + bytes([first[-1] ^ 1])
        self.assertEqual(self.b.receive("left", changed), "frame_conflict")
        self.assertEqual(self.b.receive("left", last), "partial")
        self.now += 130
        self.b.tick()
        self.assertEqual(self.b.stats["partial_expired"], 1)
        self.assertEqual(self.b.status()["queues"]["left"]["incomplete"], 0)
        self.assertEqual(self.drain(), [])

    def test_capacity_limits_both_directions_and_expiry(self):
        self.b = self.bridge(queue_count=1)
        self.put(self.packet())
        for _ in range(100):
            self.assertEqual(self.put(self.packet()), "queue_full")
        self.assertEqual(self.b.status()["queues"]["right"]["count"], 1)
        self.assertEqual(self.put(self.packet(to=self.left, sender=self.right), "right"), "queued")
        self.assertEqual(len(self.drain("left")), 2)
        self.now += 46
        self.assertEqual(self.drain(), [])
        self.assertEqual(self.b.stats["queue_expired"], 1)
        self.b = self.bridge(queue_bytes=511)
        self.assertEqual(self.put(self.packet()), "queue_full")
        self.now = 199
        self.assertEqual(self.put(self.packet(size=440, to=self.left), "right"), "insufficient_time")
        self.now = 200
        self.assertEqual(self.put(self.packet()), "expired_route")
        self.now = 100
        self.assertTrue(self.b.status()["closed"])

    def test_tagged_modem_late_answer_cannot_complete_next_tx_across_reopen(self):
        modem = Modem(self.b, "right")
        raw = self.packet(size=148)
        self.put(raw)
        old = modem.outgoing().split()[1]
        self.now += 12
        self.b.tick()
        self.assertEqual(self.b.stats["tx_unknown"], 1)
        self.put(raw)
        new = modem.outgoing().split()[1]
        modem.feed(b"TXOK\nTXOKID " + old + b"\n")
        self.assertNotEqual(old, new)
        self.assertIsNone(modem.outgoing())
        self.assertEqual(self.b.status()["queues"]["right"]["count"], 1)
        self.b.disconnect()
        self.put(raw)
        reopened = Modem(self.b, "right")
        self.now += 1
        fresh = reopened.outgoing().split()[1]
        reopened.feed(b"TXOKID " + new + b"\n")
        self.assertEqual(self.b.stats["stale_answer"], 2)
        reopened.feed(b"TXERRID " + fresh + b" busy\n")
        self.assertEqual(self.b.stats["tx_error"], 1)
        self.assertEqual(self.b.stats["handed_over"], 0)

    def test_monitor_counts_envelopes_and_unanswered_transmissions(self):
        from aamio_bridge.cli import monitor
        self.put(self.packet())
        token, _ = self.b.transmit("right")
        self.b.result("right", token, True)
        pending = monitor(self.b.status(), "up")
        self.assertEqual((pending["queued"], pending["handed_over"]), (1, 0))
        self.drain()
        self.put(self.packet(size=148))
        self.now += 1
        self.b.transmit("right")
        self.b.disconnect()
        stopped = monitor(self.b.status(), "stopped")
        self.assertEqual((stopped["queued"], stopped["handed_over"], stopped["tx_unknown"]), (0, 1, 1))

    def test_fake_modems_and_shutdown(self):
        data = self.packet()
        inbound = b"".join(b"RX " + b64url(f).encode() + b"\n" for f in carry.split(data, 255))
        clock = self
        frames = []

        class Port:
            def __init__(self, raw):
                self.raw = raw
                self.closed = False

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.closed = True

            def read(self, count):
                raw, self.raw = self.raw[:count], self.raw[count:]
                return raw

            def write(self, raw):
                command, token, body = raw.split()
                clock.assertEqual(command, b"TXID")
                frames.append(unb64url(body.decode()))
                self.raw += b"TXOKID " + token + b"\n"
                return len(raw)

        ports = {"a": Port(inbound), "b": Port(b"RX !\n" + b"x" * (MAX_LINE + 1) + b"\n")}
        # Let the final answer be read before expiring the route.
        def advance(_):
            self.now += 0.1
            if self.now > 25:
                raise AssertionError("loop did not stop")
            if self.b.stats["handed_over"]:
                self.now = 200

        with patch("aamio_bridge.modem.time.sleep", side_effect=advance):
            serve(self.b, "a", "b", open_port=lambda name, *a, **kw: ports[name])
        self.assertEqual(carry.reassemble(frames), data)
        self.assertEqual(self.b.stats["bad_line"], 1)
        self.assertEqual(self.b.stats["line_too_long"], 1)
        self.assertTrue(all(p.closed for p in ports.values()))

    def test_nominal_frame_pause_and_attempt_budget(self):
        raw = self.packet()
        self.put(raw)
        token, first = self.b.transmit("right")
        self.b.result("right", token, True)
        self.assertIsNone(self.b.transmit("right"))
        self.now += len(first) / 250
        self.assertEqual(len(self.drain()), 7)
        for _ in range(3):
            self.put(raw)
            self.assertEqual(len(self.drain()), 8)
        self.put(raw)
        self.assertEqual(self.drain(), [])
        self.assertEqual(self.b.stats["budget_exhausted"], 1)
        self.now += 60
        self.put(raw)
        self.assertEqual(len(self.drain()), 8)

    def test_bad_config_and_custom_serial_limits(self):
        from aamio_bridge.cli import layout
        from argparse import ArgumentTypeError
        self.assertEqual(layout("100,4,300,200").capacity, 300)
        for bad in ["100", "1,2,3,4", "255,0,500,1", "200,7,256,0", "60,2,1024,1000"]:
            with self.assertRaises(ArgumentTypeError):
                layout(bad)

    def test_failed_attempts_also_consume_budget(self):
        for _ in range(256):
            self.put(self.packet(size=148))
            attempt = self.b.transmit("right")
            if attempt is None:
                break
            self.b.result("right", attempt[0], False)
            self.now += 0.26
        self.assertGreater(self.b.stats["budget_exhausted"], 0)
        self.assertLessEqual(self.b.spent["right"], 2500)
        self.assertEqual(self.b.stats["handed_over"], 0)

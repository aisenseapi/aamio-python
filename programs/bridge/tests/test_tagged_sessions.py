"""Deterministic clocks, two simulated local modems and disposable endpoint keys."""
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

from aamio import carry
from aamio.crypto import Keys, b64url, unb64url
from aamio_bridge.bridge import Bridge, Link
from aamio_bridge.modem import Modem, serve

try:
    from aamio_serial import transport
except ModuleNotFoundError as exc:
    if exc.name != "aamio_serial":
        raise
    transport = None


class Port:
    def __init__(self, incoming=b""):
        self.incoming = incoming
        self.lines = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True

    def read(self, count):
        take = min(53, count)  # split even short RX lines, including their metadata
        chunk, self.incoming = self.incoming[:take], self.incoming[take:]
        return chunk

    def write(self, line):
        self.lines.append(line)
        _, tag, _ = line.split()
        self.incoming += b"TXOKID " + tag + b" sent\r\n"
        return len(line)


class Sessions(TestCase):
    def setUp(self):
        self.left, self.right = Keys.generate(), Keys.generate()
        self.now, self.utc = 10., 100.
        self.link = self.make()

    def make(self, **kw):
        return Bridge(carry.hint(self.left.public_raw), carry.hint(self.right.public_raw),
                      300, clock=lambda: self.now, wall=lambda: self.utc, **kw)

    def packet(self, size=160, reverse=False):
        sender, peer = (self.right, self.left) if reverse else (self.left, self.right)
        return carry.write(sender, peer.public_raw, carry.SEALED, carry.MESSAGE,
                           0, b"12345678", 1, 100, b"x" * (size - 147))

    @staticmethod
    def lines(raw, mtu=240):
        return b"".join(b"RX " + b64url(f).encode() + b" -61\r\n" for f in carry.split(raw, mtu))

    def test_slow_link_reports_exact_empty_budget_and_rejects_next_byte(self):
        slow = Link(255, 8, 1968, 60)
        self.link = self.make(right=slow)
        state = self.link.status()
        self.assertEqual((state["envelope_bytes"], state["content_bytes"]), (573, 426))
        self.assertEqual(state["layout_envelope_bytes"], 1848)
        for size in (574, 573):
            Modem(self.link, "left").feed(self.lines(self.packet(size)))
        tx = Modem(self.link, "right")
        self.assertIsNone(tx.outgoing())
        self.assertEqual(self.link.stats["budget_exhausted"], 1)
        for _ in range(3):
            _, tag, _ = tx.outgoing().split()
            tx.feed(b"TXOKID " + tag + b"\n")
            self.now += 5
        self.assertEqual(self.link.stats["handed_over"], 1)
        self.assertEqual(self.link.spent["right"], 600)

    def test_limits_include_frame_headers_queue_and_strict_time_boundary(self):
        self.assertEqual(self.make(queue_bytes=155).status()["envelope_bytes"], 0)
        self.assertEqual(self.make(queue_bytes=156).status()["envelope_bytes"], 147)
        link = self.make(right=Link(240, 8, 1848, 250), wait=1, answer=0.5)
        self.assertEqual(link.status()["envelope_bytes"], 231)
        Modem(link, "left").feed(self.lines(self.packet(232)))
        self.assertEqual(link.stats["insufficient_time"], 1)
        self.assertEqual(len(link.queues["right"]), 0)

    def test_old_handle_cannot_complete_rx_or_take_new_work_after_disconnect(self):
        rx, tx = Modem(self.link, "left"), Modem(self.link, "right")
        message = self.lines(self.packet())
        rx.feed(message[:-1])
        self.link.disconnect()
        rx.feed(message[-1:])
        self.assertFalse(self.link.queues["right"])
        Modem(self.link, "left").feed(message)
        self.assertIsNone(tx.outgoing())
        current = Modem(self.link, "right")
        tag = current.outgoing().split()[1]
        tx.feed(b"TXOKID " + tag + b"\n")
        self.assertEqual(self.link.stats["handed_over"], 0)
        current.feed(b"TXOKID " + tag + b"\n")
        self.assertEqual(self.link.stats["handed_over"], 1)

    def test_wrong_side_wrong_tag_legacy_and_duplicate_cannot_confirm(self):
        rx, tx = Modem(self.link, "left"), Modem(self.link, "right")
        rx.feed(self.lines(self.packet()) + self.lines(self.packet()))
        tag = tx.outgoing().split()[1]
        reply = b"TXOKID " + tag + b"\n"
        rx.feed(reply)
        tx.feed(b"TXOK\nTXERRID wrong\nTXOKID wrong\n")
        self.assertEqual(self.link.stats["handed_over"], 0)
        tx.feed(reply + reply)
        self.now += 1
        fresh = tx.outgoing().split()[1]
        tx.feed(reply)
        self.assertNotEqual(fresh, tag)
        self.assertEqual(self.link.stats["stale_answer"], 5)
        self.assertEqual(self.link.stats["handed_over"], 1)
        self.now += 12
        tx.feed(b"TXOKID " + fresh + b"\n")
        self.assertEqual(self.link.stats["tx_unknown"], 1)
        self.assertEqual(self.link.stats["handed_over"], 1)

    def test_expiry_during_line_encoding_stops_write(self):
        Modem(self.link, "left").feed(self.lines(self.packet()))

        def paused(frame):
            self.utc = 300
            return b64url(frame)

        with patch("aamio_bridge.modem.b64url", side_effect=paused):
            self.assertIsNone(Modem(self.link, "right").outgoing())
        self.assertTrue(self.link.closed)
        self.assertEqual(self.link.stats["handed_over"], 0)

    def test_no_open_after_expiry_or_after_first_open_consumed_remaining_time(self):
        port = Port()

        def opening(*args, **kwargs):
            self.utc = 300
            return port

        factory = Mock(side_effect=opening)
        serve(self.link, "a", "b", open_port=factory)
        serve(self.link, "a", "b", open_port=factory)
        self.assertEqual(factory.call_count, 1)
        self.assertTrue(port.closed)

    def test_second_open_error_retires_queue_and_incomplete_groups(self):
        first = Port()
        modem = Modem(self.link, "left")
        modem.feed(self.lines(self.packet()))
        modem.feed(self.lines(self.packet(440)).splitlines(keepends=True)[0])
        with self.assertRaises(OSError):
            serve(self.link, "a", "b", open_port=Mock(side_effect=[first, OSError("offline")]))
        self.assertTrue(first.closed)
        self.assertEqual(self.link.stats["queue_discarded"], 1)
        self.assertEqual(self.link.stats["partial_discarded"], 1)
        self.assertFalse(self.link.queues["right"])
        self.assertFalse(self.link.rx["left"].groups)

    def test_short_write_stops_both_ports_without_retry_and_preserves_budget(self):
        first, second = Port(self.lines(self.packet())), Port()
        second.write = Mock(return_value=1)
        with self.assertRaisesRegex(OSError, "short_write"):
            serve(self.link, "a", "b", open_port=Mock(side_effect=[first, second]))
        self.assertTrue(first.closed and second.closed)
        self.assertEqual(second.write.call_count, 1)
        self.assertEqual(self.link.stats["tx_unknown"], 1)
        self.assertEqual(self.link.stats["handed_over"], 0)
        self.assertEqual(self.link.spent["right"], 169)

    def test_duplex_ports_with_different_frame_sizes(self):
        self.link = self.make(right=Link(64, 8, 440, 250))
        forward, back = self.packet(440), self.packet(440, True)
        a, b = Port(self.lines(forward)), Port(self.lines(back, 64))

        def advance(_):
            self.now += 0.05
            self.assertLess(self.now, 60)
            if self.link.stats["handed_over"] == 2:
                self.utc = 300

        with patch("aamio_bridge.modem.time.sleep", side_effect=advance):
            serve(self.link, "a", "b", open_port=Mock(side_effect=[a, b]))
        self.assertEqual((len(a.lines), len(b.lines)), (2, 8))
        for port, raw, receiver, sender in ((a, back, self.left, self.right), (b, forward, self.right, self.left)):
            frames = []
            for line in port.lines:
                self.assertRegex(line, rb"^TXID [0-9a-f]{32} [a-zA-Z0-9_-]+\n$")
                frames.append(unb64url(line.split()[2].decode("ascii")))
            self.assertEqual(carry.reassemble(frames), raw)
            self.assertEqual(carry.read(raw, receiver, [sender.public_raw]).content, b"x" * 293)
        self.assertTrue(a.closed and b.closed)

    @skipUnless(transport, "optional tagged endpoint integration needs aamio-serial 0.1.3")
    def test_actual_serial_addon_as_source_and_destination_both_ways(self):
        def endpoint():
            obj = transport.Modem()
            obj.settings = transport.Settings({"AAMIO_SERIAL_PORT": "simulated",
                                               "AAMIO_SERIAL_PROTOCOL": "tagged",
                                               "AAMIO_SERIAL_MAX_FRAME": "240"})
            obj.sleep = Mock()
            obj.say = Mock()
            return obj

        a, b = endpoint(), endpoint()
        for rev, source, target, incoming, outgoing in (
                (False, a, b, "left", "right"), (True, b, a, "right", "left")):
            rx, tx = Modem(self.link, incoming), Modem(self.link, outgoing)

            def medium(line):
                command, token, frame = line.split()
                self.assertEqual(command, b"TXID")
                rx.feed(b"RX " + frame + b"\n")
                source.line("TXOKID " + token.decode())
                return len(line)

            source.port = Mock()
            source.port.write.side_effect = medium
            raw = self.packet(440, reverse=rev)
            for index, frame in enumerate(carry.split(raw, 240)):
                sent = source.send(str(index), {"frame": b64url(frame)})
                self.assertEqual(sent["t"], "sent")
            for _ in range(2):
                _, token, data = tx.outgoing().split()
                target.line("RX " + data.decode())
                tx.feed(b"TXOKID " + token + b"\n")
                self.now += 1
            received = [call.args[0] for call in target.say.call_args_list]
            self.assertEqual([row["t"] for row in received], ["received"] * 2)
            self.assertEqual(carry.reassemble([unb64url(row["frame"]) for row in received]), raw)
        self.assertEqual(self.link.stats["handed_over"], 2)

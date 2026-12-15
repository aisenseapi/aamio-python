"""Bridge has no dependency on a journal, partner home or running relay."""
import contextlib
import io
import json
import time
import unittest
from unittest.mock import patch

from aamio.crypto import b64url, Keys
from aamio_bridge.cli import arguments, execute


class BridgeCommands(unittest.TestCase):
    def test_initial_dashes_in_public_keys_are_values(self):
        key = b64url(bytes([251, 224]) + bytes(30))
        self.assertTrue(key.startswith("--"))
        link = arguments(["link", "limits", "--left-key", key, "--right-key", key, "--expires", "40"])
        self.assertEqual((link.left_key, link.right_key), (key, key))

    def test_limits_use_real_public_keys(self):
        out = io.StringIO()
        args = arguments(["link", "limits", "--left-key", Keys.generate().public,
                          "--right-key", Keys.generate().public, "--expires", str(int(time.time()) + 120)])
        with contextlib.redirect_stdout(out):
            execute(args)
        self.assertEqual(json.loads(out.getvalue())["envelope_bytes"], 1848)
        args.right_key = args.left_key
        with self.assertRaisesRegex(ValueError, "ambiguous_route"):
            execute(args)
        args.right_key = b64url(bytes(32))
        with self.assertRaisesRegex(ValueError, "bad_key"):
            execute(args)

    def test_monitor_never_reports_up_if_route_elapsed_during_open(self):
        out = io.StringIO()

        def elapsed(bridge, left, right, baud, report):
            bridge.closed = True
            report(bridge.status())

        args = arguments(["link", "run", "--left-key", Keys.generate().public, "--left-port", "a",
                          "--right-key", Keys.generate().public, "--right-port", "b",
                          "--expires", str(int(time.time()) + 120), "--monitor"])
        with patch("aamio_bridge.cli.serve", side_effect=elapsed), contextlib.redirect_stdout(out):
            execute(args)
        self.assertEqual(json.loads(out.getvalue())["state"], "stopped")

    def test_monitor_outputs_stopped_on_link_interruption(self):
        out = io.StringIO()

        def interrupt(bridge, left, right, baud, report):
            report(bridge.status())
            raise KeyboardInterrupt

        args = arguments(["link", "run", "--left-key", Keys.generate().public, "--left-port", "a",
                          "--right-key", Keys.generate().public, "--right-port", "b",
                          "--expires", str(int(time.time()) + 120), "--monitor"])
        with patch("aamio_bridge.cli.serve", side_effect=interrupt), contextlib.redirect_stdout(out):
            with self.assertRaises(KeyboardInterrupt):
                execute(args)
        results = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([r["state"] for r in results], ["up", "stopped"])
        for row in results:
            self.assertEqual(set(row), {"version", "kind", "observed_at", "state",
                                        "queued", "handed_over", "tx_unknown"})
            self.assertEqual((row["kind"], row["version"], row["queued"]), ("bridge", 1, 0))

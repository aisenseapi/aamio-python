"""Files v2 local cutoff checks. No network or active home."""
from contextlib import redirect_stderr
import io
import sys
import unittest
from unittest.mock import Mock, patch

from aamio_files import transfer
from aamio_files.v2 import cli


class Choices(unittest.TestCase):
    def refused(self, words):
        message = io.StringIO()
        with patch.object(sys, "argv", ["aamio-files", *words]), redirect_stderr(message), \
                patch.object(cli, "execute") as start, self.assertRaises(SystemExit) as error:
            transfer.main()
        self.assertEqual(error.exception.code, 2)
        start.assert_not_called()
        return message.getvalue()

    def test_v1_refused_before_home(self):
        self.assertIn("--v2", self.refused(["send", "peer", "x", "--single-attempt"]))

    def test_old_core_fails_closed(self):
        with patch.object(cli.Runtime, "send", lambda self, to, text, data: None):
            for words in (["send", "peer", "x", "--v2"], ["resume", "peer", "x", "a"*32],
                          ["sync", "peer", "dir", "--select", "*.bin"]):
                self.assertIn("local_send_until", self.refused([*words, "--single-attempt"]))

    def link(self):
        link = transfer.CarriedLink.__new__(transfer.CarriedLink)
        link.key = "peer"
        link.timeout = 7
        link.runtime = Mock()
        link.runtime.send.return_value = {"status": "confirmed"}
        link.single_attempt = True
        return link

    def test_one_attempt_per_application_message_inclusive_seconds(self):
        link = self.link()
        with patch.object(transfer.time, "time", return_value=1900000000.75):
            link.send({"kind": "part"})
        self.assertEqual(link.runtime.send.call_args.kwargs, {"local_send_until": 1900000006})

    def test_no_second_attempt_after_session_unknown(self):
        link = self.link()
        link.runtime.send.return_value = {"status": "unknown", "ended": "session_unknown"}
        with self.assertRaisesRegex(transfer.TransferError, "Single attempt"):
            link.send({"kind": "part"})
        link.runtime.send.assert_called_once()

    def test_ordinary_traffic_has_no_cutoff(self):
        link = self.link()
        link.single_attempt = False
        link.send({"kind": "part"})
        self.assertFalse(link.runtime.send.call_args.kwargs)


if __name__ == "__main__":
    unittest.main(verbosity=2)

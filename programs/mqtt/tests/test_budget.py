"""Offline checks with the standard library and optionally the real carry code."""
import contextlib
import io
import json
import unittest

from pathlib import Path
import runpy
from types import SimpleNamespace

budget = SimpleNamespace(**runpy.run_path(str(Path(__file__).resolve().parents[1] / "examples/budget.py")))


def example(**kwargs):
    return budget.plan(**({"sender": (0, 0), "receiver": (0, 0),
                           "seconds": 604800, "interval": 30} | kwargs))


class TestBudget(unittest.TestCase):
    def test_week_at_30_seconds(self):
        plan = example()
        self.assertEqual(plan["samples"], 20160)
        self.assertEqual(plan["status"], "over_budget")
        self.assertEqual(plan["planned"]["first_over_sample"], 3334)
        self.assertEqual(plan["planned"]["first_over_at_s"], 99990)
        self.assertEqual(plan["planned"]["first_limit"], ["receiver"])
        self.assertEqual(plan["planned"], plan["restart_each_sample"])

    def test_session_rollover_and_batch_boundaries(self):
        # 540 s of use, indices 0..17 at 30 s. New sessions at t=540 and t=600 (restart).
        for n, expected in [(1, 1), (18, 1), (19, 2), (20, 2), (21, 3), (38, 3), (39, 4)]:
            with self.subTest(count=n):
                scenario = example(seconds=n*30, batch=20)["planned"]
                self.assertEqual(scenario["sessions"], expected)
                self.assertEqual(scenario["sender_needed"], n + expected)
                self.assertEqual(scenario["receiver_needed"], n + 2*expected)

    def test_partial_interval_and_non_integer_session_ratio(self):
        # The sample at t=61 belongs to a 62 s run, but not a 61 s run.
        self.assertEqual(example(interval=61, seconds=61)["samples"], 1)
        self.assertEqual(example(interval=61, seconds=62)["samples"], 2)
        self.assertEqual(example(interval=61, seconds=549, batch=100)["planned"]["sessions"], 1)
        self.assertEqual(example(interval=61, seconds=550, batch=100)["planned"]["sessions"], 2)

    def test_whole_home_can_bind_on_both_sides(self):
        q = example(sender=(3, 99996), receiver=(1, 99994), seconds=60)
        self.assertEqual(q["planned"]["complete_before_limit"], 2)
        self.assertEqual(q["planned"]["first_limit"], ["sender", "receiver"])
        self.assertEqual(q["status"], "within_estimate")
        self.assertEqual(example(sender=(1, 99999))["planned"]["first_limit"], ["sender"])
        self.assertEqual(example(receiver=(1, 99998))["planned"]["first_limit"], ["receiver"])

    def test_old_records_and_reserve(self):
        q = example(receiver=(9994, 99994), seconds=60, reserve=1)
        self.assertEqual(q["receiver_free_after_reserve"], 5)
        self.assertEqual(q["status"], "over_budget")
        self.assertEqual(example(sender=(10000, 15000))["planned"]["complete_before_limit"], 0)
        self.assertEqual(example(receiver=(1, 99999), reserve=100)["receiver_free_after_reserve"], 0)

    def test_restarts_can_change_assessment(self):
        q = example(interval=90, lifetime=3600, window=600, batch=100)
        self.assertEqual(q["status"], "depends_on_reuse")
        self.assertEqual(q["planned"]["receiver_needed"], 7124)
        self.assertEqual(q["restart_each_sample"]["receiver_needed"], 20160)

    def test_bad_input(self):
        for key, value in [("seconds", 0), ("interval", 5), ("batch", 101), ("batch", True),
                           ("lifetime", 60), ("lifetime", 86401), ("window", 601),
                           ("reserve", -1), ("sender", (3, 2)), ("sender", (10001, 10001)),
                           ("receiver", (0, 100001)), ("receiver", (True, 50))]:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                example(**{key: value})

    def test_cli_codes(self):
        for interval, expected in [(30, 4), (90, 3), (300, 0)]:
            stream = io.StringIO()
            with contextlib.redirect_stdout(stream):
                code = budget.main(["--sender", "0", "0", "--receiver", "0", "0",
                                    "--seconds", "604800", "--interval", str(interval),
                                    "--batch", "100", "--lifetime", "3600", "--window", "600"])
            self.assertEqual(code, expected)
            self.assertEqual(json.loads(stream.getvalue())["scope"], "estimated_record_counts_only")

    def test_no_implicit_counters(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as exc:
            budget.main(["--seconds", "300", "--interval", "30"])
        self.assertEqual(exc.exception.code, 2)

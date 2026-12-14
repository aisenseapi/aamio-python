"""The local status against the vectors every client shares: tests/local_status_vectors.json.

The same file lies in aamio-js (test/) and aamio-php (tests/), and in the readers of the smaller clients. A reader case
is a file as bytes and two clocks, and the whole reading that must come out of it. A writer case is one monitored
owner, step by step, and the whole snapshot each step must write, or none. Nothing here starts a runtime.
"""
from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from aamio import local_status as status

HERE = Path(__file__).resolve().parent
VECTORS = json.loads((HERE / "local_status_vectors.json").read_text(encoding="utf-8"))
HOME = HERE / "a-home-that-is-never-opened"


def same(actual, expected):
    # As text, so that false, 0 and 0.0 are three things, whatever the order of the members.
    assert json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)


def test_the_vectors_are_the_format_this_test_reads():
    cases = VECTORS["reader"] + VECTORS["writer"]
    assert VECTORS["format"] == "aamio-local-status-vectors/1"
    assert VECTORS["reader"] and VECTORS["writer"] and len({case["id"] for case in cases}) == len(cases)


@pytest.mark.parametrize("case", VECTORS["reader"], ids=lambda case: case["id"])
def test_every_reader_case_reads_as_the_vectors_say(case):
    assert sum(key in case for key in ("input_hex", "input_utf8", "missing")) == 1
    raw = None
    if "input_hex" in case:
        raw = bytes.fromhex(case["input_hex"])
    elif "input_utf8" in case:
        raw = case["input_utf8"].encode("utf-8")
    if "pad_to_bytes" in case:
        assert len(raw) < case["pad_to_bytes"]
        raw = raw.ljust(case["pad_to_bytes"], b" ")

    def read_once(path):
        # The one place where the reader touches the disk: the file's bytes, or that nothing is at the name.
        assert path == HOME / status.FILE
        if raw is None:
            raise FileNotFoundError
        return raw

    # The calendar clock and the steady clock, each where the module reads it and nowhere else.
    clock = SimpleNamespace(time=lambda: case["wall_s"])
    with patch.object(status, "time", clock), patch.object(status, "_steady", lambda: case["steady_s"]), \
            patch.object(status, "_read_once", read_once):
        actual = status.read_status(HOME)
    same(actual, json.loads(case["expected_utf8"]))
    assert not HOME.exists(), "reading never makes the home"


@pytest.mark.parametrize("case", VECTORS["writer"], ids=lambda case: case["id"])
def test_every_writer_step_writes_what_the_vectors_say(case):
    writes, said = [], []

    def save(path, value, tries=None):
        assert path == status.FILE
        writes.append(deepcopy(value))

    monitor = status.Monitor(SimpleNamespace(home_released=False, _save_json=save, log=said.append))
    monitor.generation = case["generation"]
    for index, step in enumerate(case["steps"]):
        clock = SimpleNamespace(time=lambda: case["wall_s"] + step["elapsed_s"])
        writes.clear()
        with patch.object(status, "time", clock), patch.object(status, "_steady", lambda: case["steady_s"] + step["elapsed_s"]), \
                patch.object(status, "observe", return_value=deepcopy(case["observations"])):
            for send in step["sends"]:
                monitor.sent(*send)
            {"sample": monitor.sample, "close": monitor.close}[step["action"]]()
        expected = step["expected_write"]
        same(writes, [] if expected is None else [expected])
        # A monitor says a line only when something went wrong, and never raises it into its owner.
        assert said == [], said


def test_the_vectors_are_the_same_bytes_in_the_clients_beside_this_one():
    own = (HERE / "local_status_vectors.json").read_bytes().replace(b"\r\n", b"\n")
    beside = [HERE.parents[1] / "aamio-js" / "test" / "local_status_vectors.json", HERE.parents[1] / "aamio-php" / "tests" / "local_status_vectors.json"]
    found = [path for path in beside if path.is_file()]
    if not found:
        pytest.skip("no other client beside this checkout")
    for path in found:
        assert path.read_bytes().replace(b"\r\n", b"\n") == own, path

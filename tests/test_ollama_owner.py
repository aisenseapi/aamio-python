"""A failed second start may not recover work owned by a live process."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
PATHS = [str(ROOT / "src"), str(ROOT / "programs" / "ollama" / "src")]
sys.path[:0] = PATHS

from aamio_ollama import protocol, worker
from aamio_ollama.config import parse


def settings(tmp_path):
    return {"home": str(tmp_path / "home"), "host": "http://127.0.0.1:9", "model": "test:1b",
            "allowed_keys": ["A" * 43], "model_tries": 2}


def states(jobs):
    work = jobs.db.execute("SELECT state FROM jobs ORDER BY request_id")
    greeting = jobs.db.execute("SELECT state FROM greetings WHERE post='p1'").fetchone()
    return [row[0] for row in work] + [greeting[0]]


def test_a_second_process_cannot_recover_the_first_owners_jobs_or_greetings(tmp_path):
    values = settings(tmp_path)
    config = parse(values)
    peer = config.allowed_keys[0]
    with worker.Worker(config) as owner:
        jobs = owner.jobs
        for number in ("1", "2"):
            ask = protocol.Ask(peer, number * 32, "ab" * 32, number, protocol.question_sha(number), "lan")
            assert jobs.take(ask, 16, 2, 30)[0] == "new"
        jobs.claim_question()
        jobs.answered(jobs.claim_question(), "Two.")
        jobs.claim_answer()
        assert jobs.greeting_new("p1", peer, "abcdefghijklmnopqrst", 300, 10) == "new"
        jobs.claim_greeting()
        assert states(jobs) == ["generating", "sending", "sending"]

        # Run an actual competitor. A second Worker in this process hits a different lock check.
        other = """
import json, sys
sys.path[:0] = json.loads(sys.argv[1])
from aamio.errors import CodedRuntimeError
from aamio_ollama.config import parse
from aamio_ollama.worker import Worker
try:
    with Worker(parse(json.loads(sys.argv[2]))):
        raise AssertionError("two owners")
except CodedRuntimeError as error:
    print(error.error_code)
"""
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("AAMIO_")}
        result = subprocess.run([sys.executable, "-I", "-B", "-c", other, json.dumps(PATHS), json.dumps(values)],
                                env=env, capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "home_in_use"
        assert states(jobs) == ["generating", "sending", "sending"]

    # The real next owner must still recover work after the first owner has gone.
    with worker.Worker(config) as next_owner:
        assert states(next_owner.jobs) == ["received", "uncertain", "uncertain"]


def test_a_queue_open_failure_releases_the_home(tmp_path, monkeypatch):
    config = parse(settings(tmp_path))
    partner = worker.Worker(config)

    def unavailable(*args, **kwargs):
        raise OSError("queue unavailable")

    with monkeypatch.context() as m:
        m.setattr(worker, "Jobs", unavailable)
        with pytest.raises(OSError, match="queue unavailable"):
            partner.open()
    assert partner.rt is None and partner.jobs is None
    with worker.Worker(config) as next_owner:
        assert next_owner.jobs is not None

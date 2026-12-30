"""Metered partner jobs in the real queue. Use temporary keys, never the operator's home."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import json
import shutil
from pathlib import Path
import sqlite3
import sys
import threading
import time

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "programs/ollama/src")]

from aamio.crypto import Keys
from aamio_ollama import knowledge, ledger, model, protocol, receipt
from aamio_ollama.config import Config, Customer, parse
from aamio_ollama.jobs import JobsError
from aamio_ollama.worker import Worker

A, B = Keys.generate().public, Keys.generate().public
MODEL = "test:1b"
RID = "1" * 32


def config(tmp_path, **settings):
    defaults = dict(metering=True, receipts=True, resend_gap=0, max_pending_per_peer=10,
                    customers=(Customer("A", A, 12, 8), Customer("B", B, 18, 12)))
    return Config(str(tmp_path), MODEL, (A, B), **{**defaults, **settings})


class Runtime:
    def __init__(self):
        self.keys = Keys.generate()
        self.rows = []
        self.outcome = "confirmed"

    def start(self, require_inbox):
        pass

    def close(self):
        pass

    def name_for_key(self, peer):
        return "partner"

    def send(self, peer, text, data, answers):
        self.rows.append((peer, text, data["ollama"], answers))
        return {"status": self.outcome}


@pytest.fixture
def setup(tmp_path):
    rt = Runtime()
    known = config(tmp_path)
    calls = []
    clock = [1800000000]

    def chat(port, name, system, question, *args, **kwargs):
        calls.append(question)
        model.record_usage(name, {"prompt_eval_count": 6, "eval_count": 4})
        return "answer"

    def make(cfg=known, generate=chat):
        w = Worker(cfg, runtime_factory=lambda: rt, chat=generate, clock=lambda: clock[0])
        w.route = lambda peer: (None, None)
        w._delivery_route = w.route
        return w

    return make, rt, known, calls, clock


def take(w, rid=RID, peer=A, text="question", via="lan"):
    ask = protocol.Ask(peer, rid, "a" * 64, text, protocol.question_sha(text), via,
                       reply_to="b" * 20 if via == "door" else None)
    return w.jobs.take(ask, 20, 10, 0, (30, 1000) if via == "door" else None, separate=True)[0]


def summary(cfg, who="A"):
    return ledger.admin(cfg, "usage", partner=who)["customers"][0]


def test_debit_once_after_lost_delivery_ack_restart_and_pruning(setup):
    make, rt, cfg, calls, clock = setup
    rt.outcome = "unknown"
    with make() as w:
        assert take(w) == "new"
        assert w.answer_next() and w.deliver_next()
        assert w.jobs._row(A, RID)["state"] == "uncertain"
        signed = rt.rows[0][2]["receipt"]
        assert receipt.verify(signed, rt.keys.public, A, RID, protocol.question_sha("question"))
        assert (signed["input_remaining"], signed["output_remaining"]) == (6, 4)
    rt.outcome = "confirmed"
    with make() as w:
        assert take(w) == "resend"
        assert w.deliver_next() and not w.answer_next()
        assert rt.rows[-1][2]["receipt"] == signed
        assert take(w, text="different question") == "conflict"
        assert take(w, via="door") == "conflict"
        clock[0] += 3 * 86400
        assert w.jobs.prune(48 * 3600) == 1
        assert take(w) == "new"
        assert w.answer_next() and w.deliver_next()
        assert rt.rows[-1][2]["code"] == "meter_expired"
        assert len(calls) == summary(cfg)["answers"] == 1
        columns = {row["name"] for row in w.jobs.db.execute("PRAGMA table_info(meter_answers)")}
        assert not columns.intersection({"question", "answer", "question_sha", "receipt_json"})


def test_charge_rollback_crash_during_settlement_and_resume(setup):
    make, rt, cfg, calls, clock = setup
    with make() as w:
        take(w)
        w.jobs.db.execute("""CREATE TRIGGER test_failure BEFORE UPDATE OF answer ON jobs
                             WHEN NEW.kind='answer' BEGIN SELECT RAISE(ABORT,'no room'); END""")
        with pytest.raises(sqlite3.IntegrityError):
            w.answer_next()
        assert summary(cfg)["input_remaining"] == 12
        assert not w.jobs.db.execute("SELECT 1 FROM meter_answers").fetchall()
        assert w.jobs._row(A, RID)["state"] == "generating"
        w.jobs.db.execute("DROP TRIGGER test_failure")
    # Nothing was charged, so the question goes to the model again as any other does, and is charged once.
    with make() as w:
        assert not w.deliver_next() and w.answer_next() and w.deliver_next()
        assert rt.rows[-1][2]["kind"] == "answer" and summary(cfg)["input_remaining"] == 6
        assert summary(cfg)["answers"] == 1 and len(calls) == 2


def test_the_accounts_can_be_read_after_a_crash_before_the_program_starts_again(setup):
    make, rt, cfg, calls, clock = setup
    after = replace(cfg, home=str(Path(cfg.home) / "crashed"))
    path = Path(after.jobs_path)
    path.parent.mkdir(parents=True)
    with make() as w:
        take(w)
        w.answer_next()
        # What a killed program leaves behind: a transaction that was never finished, with the journal that undoes it.
        db = w.jobs.db
        db.execute("PRAGMA cache_size=1")
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE meter_accounts SET balance_in=0")
        db.execute("CREATE TABLE unfinished(x)")
        db.executemany("INSERT INTO unfinished VALUES(?)", [("x" * 4000,)] * 20)
        for end in ("", "-journal"):
            shutil.copy(cfg.jobs_path + end, str(path) + end)
        db.execute("ROLLBACK")
    assert summary(after) == summary(cfg) and summary(after)["input_remaining"] == 6


def test_a_question_whose_tries_are_used_up_by_stops_ends_without_a_charge(setup):
    make, rt, cfg, calls, clock = setup
    with make() as w:
        take(w)
        for _ in range(2):
            assert w.jobs.claim_question(metering=True)
            w.jobs.resume(2)
        assert w.deliver_next()
        assert rt.rows[-1][2]["code"] == "interrupted" and summary(cfg)["answers"] == 0 and not calls


def test_a_short_outage_gives_the_paying_partner_an_answer_charged_once(setup):
    make, rt, cfg, calls, clock = setup
    tries = []

    def chat(port, name, *args, **kwargs):
        tries.append(1)
        if len(tries) == 1:
            raise model.ModelError("timeout", "slow", True)
        model.record_usage(name, {"prompt_eval_count": 6, "eval_count": 4})
        return "answer"

    with make(generate=chat) as w:
        take(w)
        assert w.answer_next() and not w.deliver_next()
        clock[0] += 3600
        assert w.answer_next() and w.deliver_next()
        assert rt.rows[-1][2]["kind"] == "answer" and len(tries) == 2
        assert (summary(cfg)["answers"], summary(cfg)["input_remaining"]) == (1, 6)
        # The failed try cost the partner nothing, not a question of the day either.
        assert not w.jobs.db.execute("SELECT 1 FROM meter_unpaid").fetchall()


def test_a_nearly_empty_balance_stops_the_model_after_three_tries_until_a_credit(setup):
    make, rt, cfg, calls, clock = setup
    cfg = replace(cfg, customers=(Customer("A", A, 5, 100),))
    ids = iter(range(100, 200))

    def ask(w):
        take(w, "%032d" % next(ids))
        w.answer_next()
        w.deliver_next()
        return rt.rows[-1][2].get("code")

    with make(cfg) as w:
        assert [ask(w) for _ in range(10)] == ["meter_exhausted"] * 10
        assert len(calls) == 3 and summary(cfg)["input_remaining"] == 5
    with make(cfg) as w:
        # A restart is no new chance, and a credit is one.
        assert ask(w) == "meter_exhausted" and len(calls) == 3
        for command in ("balance", "usage"):
            row = ledger.admin(cfg, command, partner="A")["customers"][0]
            assert row["blocked"] and row["blocked_reason"] == "unaffordable"
            assert row["input_remaining"] == 5 and row["consecutive_unaffordable"] == 3
        ledger.admin(cfg, "credit", partner="A", input_tokens=4, credit_id="c-1")
        row = summary(cfg)
        assert not row["blocked"] and row["blocked_reason"] is None and row["consecutive_unaffordable"] == 0
        assert ask(w) is None and len(calls) == 4 and summary(cfg)["input_remaining"] == 3
        # The paid answer started the count over.
        assert [ask(w) for _ in range(5)] == ["meter_exhausted"] * 5 and len(calls) == 7


def test_a_paid_answer_starts_the_count_of_unaffordable_ones_over(setup):
    make, rt, cfg, calls, clock = setup

    def chat(port, name, system, question, *args, **kwargs):
        calls.append(question)
        model.record_usage(name, {"prompt_eval_count": 6 if question == "long" else 2, "eval_count": 1})
        return "answer"

    with make(replace(cfg, customers=(Customer("A", A, 5, 100),)), chat) as w:
        for n, question in enumerate(["long", "long", "short", "long", "long", "long", "long", "short"]):
            take(w, "%032d" % n, text=question)
            w.answer_next()
            w.deliver_next()
    # The last two never reach the model: the balance could not pay for three in a row.
    assert calls == ["long", "long", "short", "long", "long", "long"]
    assert [s.get("code") for _, _, s, _ in rt.rows] == ["meter_exhausted"] * 2 + [None] + ["meter_exhausted"] * 5


@pytest.mark.parametrize("incoming,outgoing,reason", [(0, 0, "input_exhausted"), (0, None, "input_exhausted"),
                                                       (None, 0, "output_exhausted"), (None, None, None)])
def test_account_status_before_first_use_does_not_create_a_database(setup, incoming, outgoing, reason):
    _, _, cfg, *_ = setup
    row = summary(replace(cfg, customers=(Customer("A", A, incoming, outgoing),)))
    assert row["blocked"] is (reason is not None) and row["blocked_reason"] == reason
    assert row["consecutive_unaffordable"] == 0 and not Path(cfg.jobs_path).exists()


def test_daily_limit_takes_precedence_over_empty_balances_then_expires(setup, monkeypatch):
    make, _, cfg, _, clock = setup
    gmtime = time.gmtime
    monkeypatch.setattr(time, "gmtime", lambda seconds=None: gmtime(clock[0] if seconds is None else seconds))
    cfg = replace(cfg, customers=(Customer("A", A, 6, 4, daily_questions=1),))
    with make(cfg) as w:
        take(w)
        w.answer_next()
        assert summary(cfg)["blocked_reason"] == "daily_limit"
        clock[0] += 86400
        assert summary(cfg)["blocked_reason"] == "input_exhausted"
        ledger.admin(cfg, "credit", partner="A", input_tokens=10, credit_id="topup")
        assert summary(cfg)["blocked_reason"] == "output_exhausted"


def test_the_daily_cap_counts_work_without_a_charge_but_not_a_question_the_model_never_got(setup, monkeypatch):
    make, rt, cfg, calls, clock = setup
    cfg = replace(cfg, model_tries=1, customers=(Customer("A", A, daily_questions=2),))
    codes = iter(["unreachable", "no_model", "incomplete", "timeout"])

    def call(port, method, path, payload, timeout):
        if path == "/api/show":
            return 200, b'{"details":{"format":"gguf"}}'
        calls.append(1)
        code = next(codes)
        if code == "incomplete":
            return 200, b'{"done": false}'
        raise model.ModelError(code, "oops", False)

    monkeypatch.setattr(model, "_call", call)
    clock[0] = 20000 * 86400
    with make(cfg, model.chat) as w:
        for n in range(6):
            take(w, "%032d" % n)
            w.answer_next()
            w.deliver_next()
        assert [s["code"] for _, _, s, _ in rt.rows] == ["unreachable", "no_model", "incomplete", "timeout", "meter_daily", "meter_daily"]
        assert len(calls) == 4 and (summary(cfg)["answers"], w.jobs.db.execute("SELECT count FROM meter_unpaid").fetchone()[0]) == (0, 2)


def test_preflight_timeout_does_not_spend_the_daily_question_but_an_unexpected_model_does(setup, monkeypatch):
    make, rt, cfg, calls, _ = setup
    cfg = replace(cfg, model_tries=1, customers=(Customer("A", A, daily_questions=1),))

    def call(port, method, path, payload, timeout):
        calls.append(path)
        if len(calls) == 1:
            raise model.ModelError("timeout", "show timed out", True)
        if path == "/api/show":
            return 200, b'{"details":{"format":"gguf"}}'
        return 200, json.dumps(dict(model="wrong:1b", done=True, message=dict(role="assistant", content="secret"),
                                    prompt_eval_count=12, eval_count=3)).encode()

    monkeypatch.setattr(model, "_call", call)
    with make(cfg, model.chat) as w:
        for n in range(3):
            take(w, "%032d" % n)
            w.answer_next()
            w.deliver_next()
    assert [r[2].get("code") for r in rt.rows] == ["timeout", "invalid", "meter_daily"]
    assert calls == ["/api/show", "/api/show", "/api/chat"]
    assert summary(cfg)["answers"] == 0 and all("receipt" not in r[2] and "secret" not in r[1] for r in rt.rows)


@pytest.mark.parametrize("bad_step", ["query", "reply"])
def test_rejected_translation_counts_only_when_the_main_generation_ran(setup, monkeypatch, bad_step):
    make, rt, cfg, calls, _ = setup
    cfg = parse(dict(home=cfg.home, model="small", allowed_keys=[A], metering=dict(enabled=True),
                     customers=[dict(name="A", key=A, daily_questions=1)],
                     router=dict(enabled=True, model="selector", fallback="brief"),
                     profiles=dict(brief=dict(description="Short answers"),
                                   guide=dict(description="Atlas handbook", model="book", knowledge="maps", translate_via="en")),
                     knowledge=dict(maps=dict(database="maps.db", sources=["maps.md"], keywords=["Atlas"], languages=["en"]))))
    replies = ["es", "What is Atlas 7?"] if bad_step == "query" else ["es", "What is Atlas?", "A map in 6 colors.", "Mapa de 7 colores."]

    def call(port, method, path, payload, timeout):
        if path == "/api/show":
            return 200, b'{"details":{"format":"gguf"}}'
        if path == "/v1/systemone":
            return 200, b'{"model":"selector","answers":{"route":{"type":"choice","choice":"guide"}}}'
        text = replies[len(calls) % len(replies)]
        calls.append(text)
        return 200, json.dumps(dict(done=True, message=dict(role="assistant", content=text), prompt_eval_count=9, eval_count=4)).encode()

    monkeypatch.setattr(model, "_call", call)
    monkeypatch.setattr(knowledge, "lookup", lambda *args: ["Atlas is a map."])
    with make(cfg, model.chat) as w:
        for n in range(2):
            take(w, "%032d" % n, text="¿Qué es Atlas?")
            w.answer_next()
            w.deliver_next()
    assert [r[2]["code"] for r in rt.rows] == ["invalid", "meter_daily" if bad_step == "reply" else "invalid"]
    assert len(calls) == 4 and summary(cfg)["answers"] == 0


def test_unpaid_work_and_failure_are_one_transaction_even_after_retry_and_restart(setup, monkeypatch):
    make, rt, cfg, calls, clock = setup
    cfg = replace(cfg, customers=(Customer("A", A, daily_questions=1),))

    def call(port, method, path, payload, timeout):
        calls.append(path)
        if len(calls) == 1:
            return 200, b'{"details":{"format":"gguf"}}'
        if path == "/api/chat":
            raise model.ModelError("timeout", "slow answer", True)
        raise model.ModelError("unreachable", "show unavailable", True)

    monkeypatch.setattr(model, "_call", call)
    with make(cfg, model.chat) as w:
        take(w)
        assert w.answer_next() and not w.deliver_next()
        clock[0] += 300
    with make(cfg, model.chat) as w:
        w.jobs.db.execute("""CREATE TEMP TRIGGER fail BEFORE INSERT ON meter_unpaid
                             BEGIN SELECT RAISE(ABORT,'out of space'); END""")
        with pytest.raises(sqlite3.IntegrityError):
            w.answer_next()
        assert w.jobs._row(A, RID)["state"] == "generating"
        assert not w.jobs.db.execute("SELECT 1 FROM meter_unpaid").fetchall()
    with make(cfg, model.chat) as w:
        assert w.deliver_next() and rt.rows[-1][2]["code"] == "interrupted"
        take(w, "2" * 32)
        assert w.answer_next() and w.deliver_next()
        assert rt.rows[-1][2]["code"] == "meter_daily"
        assert calls == ["/api/show", "/api/chat", "/api/show"]
        assert w.jobs.db.execute("SELECT count FROM meter_unpaid").fetchone()[0] == 1


def test_revoking_access_during_a_retry_preserves_the_spent_daily_slot(setup, monkeypatch):
    make, rt, cfg, calls, clock = setup
    cfg = replace(cfg, customers=(Customer("A", A, daily_questions=1),))

    def call(port, method, path, payload, timeout):
        calls.append(path)
        if path == "/api/show":
            return 200, b'{"details":{"format":"gguf"}}'
        raise model.ModelError("timeout", "slow answer", True)

    monkeypatch.setattr(model, "_call", call)
    with make(cfg, model.chat) as w:
        take(w)
        assert w.answer_next() and not w.deliver_next()
    clock[0] += 60
    with make(replace(cfg, allowed_keys=(B,), customers=()), model.chat) as w:
        assert w.answer_next() and not w.deliver_next()
        assert w.jobs._row(A, RID)["note"] == "not_allowed"
    with make(cfg, model.chat) as w:
        take(w, "2" * 32)
        assert w.answer_next() and w.deliver_next()
        assert rt.rows[-1][2]["code"] == "meter_daily"
        assert calls == ["/api/show", "/api/chat"]
        assert w.jobs._row(A, RID)["meter_work"] == 0
        assert summary(cfg)["answers"] == 0


def test_a_pending_retry_keeps_the_last_daily_slot_for_its_question(setup, monkeypatch):
    make, rt, cfg, calls, clock = setup
    clock[0] = int(time.time())
    cfg = replace(cfg, customers=(Customer("A", A, daily_questions=1),))

    def call(port, method, path, payload, timeout):
        if path == "/api/show":
            return 200, b'{"details":{"format":"gguf"}}'
        calls.append(payload["messages"][-1]["content"])
        if len(calls) == 1:
            raise model.ModelError("timeout", "slow answer", True)
        return 200, b'{"done":true,"message":{"role":"assistant","content":"ok"},"prompt_eval_count":3,"eval_count":1}'

    monkeypatch.setattr(model, "_call", call)
    with make(cfg, model.chat) as w:
        take(w, text="first")
        assert w.answer_next() and not w.deliver_next()
        assert summary(cfg)["blocked_reason"] == "daily_limit"
        take(w, "2" * 32, text="second")
        assert w.answer_next() and w.deliver_next()
        assert rt.rows[-1][2]["code"] == "meter_daily"
        clock[0] += 60
        assert w.answer_next() and w.deliver_next()
        assert rt.rows[-1][2]["kind"] == "answer" and calls == ["first", "first"]
        assert not w.jobs.db.execute("SELECT 1 FROM meter_unpaid").fetchall()
        assert summary(cfg)["answers"] == 1


def test_an_answer_cut_by_the_balance_says_so_and_one_cut_by_the_configuration_does_not(setup):
    from ollama_fake import FakeOllama

    make, rt, cfg, calls, clock = setup
    fake = FakeOllama()
    try:
        fake.raw = json.dumps({"message": {"role": "assistant", "content": "a part"}, "done": True, "done_reason": "length",
                               "prompt_eval_count": 6, "eval_count": 4}).encode()
        for n, (left, limit, code) in enumerate(((4, 400, "meter_exhausted"), (400, 4, "incomplete"), (400, 400, "incomplete"))):
            known = replace(cfg, home=str(Path(cfg.home) / str(n)), ollama_port=fake.port, num_predict=limit, customers=(Customer("A", A, 1000, left),))
            Path(known.home).mkdir()
            with make(known, None) as w:
                take(w)
                w.answer_next()
                w.deliver_next()
                assert rt.rows[-1][2]["code"] == code and "a part" not in rt.rows[-1][1]
                assert fake.calls[-1]["options"]["num_predict"] == 4 if n < 2 else 400
                assert summary(known)["output_remaining"] == left
    finally:
        fake.close()


def test_a_write_that_fails_once_costs_neither_the_answer_nor_a_second_charge(setup):
    """Each write after the question came in fails once, in turn. The loop goes on by itself, as after a full disk."""
    make, rt, _, calls, clock = setup
    cfg = config(Path(setup[2].home), customers=(Customer("A", A, 1000, 1000), Customer("B", B)))

    class Turns:
        left = 12
        def is_set(self):
            self.left -= 1
            return self.left < 0
        def wait(self, seconds):
            clock[0] += 60

    with make(cfg) as w:
        w.intake = lambda wait: clock.__setitem__(0, clock[0] + 60)
        real = w.jobs._write
        for failing in range(1, 8):
            seen = []

            @contextmanager
            def write():
                seen.append(1)
                if len(seen) == failing:
                    raise sqlite3.OperationalError("disk I/O error")
                with real():
                    yield

            rid = str(failing) * 32
            assert take(w, rid=rid) == "new"
            w.jobs._write = write
            w.run(Turns())
            w.jobs._write = real
            assert len(seen) >= failing and not w.stumbled
            assert [row[2]["kind"] for row in rt.rows if row[2]["id"] == rid][-1:] == ["answer"], failing
            now = summary(cfg)
            assert now["answers"] == failing and now["output_remaining"] == 1000 - 4 * failing
    # Only the settlement that failed sent its question to the model again.
    assert len(calls) == 8


def test_restart_after_settle_before_first_send_and_top_up(setup):
    make, rt, cfg, calls, clock = setup
    with make() as w:
        take(w)
        w.answer_next()
        assert not rt.rows
        signed = json.loads(w.jobs._row(A, RID)["receipt_json"])
    with make() as w:
        assert w.deliver_next()
        assert rt.rows[-1][2]["receipt"] == signed
        for n in (2, 3):
            take(w, str(n) * 32)
            w.answer_next()
            w.deliver_next()
        assert rt.rows[-1][2]["code"] == "meter_exhausted"
        assert len(calls) == 2 and summary(cfg)["output_remaining"] == 0
        for _ in range(2):
            ledger.admin(cfg, "credit", partner="A", input_tokens=6, output_tokens=4, credit_id="o-1")
        take(w, "4" * 32)
        w.answer_next()
        assert summary(cfg)["answers"] == len(calls) == 3
        assert summary(cfg)["input_remaining"] == 0


@pytest.mark.parametrize("bad", ["missing", "negative", "overspend_input", "overspend_output",
                                 "partial", "no_model", "invalid_model", "too_large"])
def test_no_leak_or_charge_on_error(setup, bad):
    make, rt, cfg, *_ = setup

    def chat(*args):
        if bad in ("partial", "no_model"):
            raise model.ModelError("incomplete" if bad == "partial" else bad, "oops", False, partial="PRIVATE")
        model.record_usage("denied" if bad == "invalid_model" else MODEL, {
            "prompt_eval_count": {"missing": None, "negative": -1, "overspend_input": 13}.get(bad, 4),
            "eval_count": 9 if bad == "overspend_output" else 1})
        return "PRIVATE" * (500 if bad == "too_large" else 1)

    with make(replace(cfg, customers=(Customer("A", A, 12, 8, models=(MODEL,)),)), chat) as w:
        take(w)
        w.answer_next()
        w.deliver_next()
        assert rt.rows[-1][2]["kind"] == "error"
        assert "receipt" not in rt.rows[-1][2] and "PRIVATE" not in rt.rows[-1][1]
        assert summary(cfg)["answers"] == 0 and summary(cfg)["input_remaining"] == 12


def test_public_door_stays_free_even_for_known_key_and_no_redirect(setup):
    make, rt, cfg, calls, clock = setup
    with make() as w:
        assert take(w, via="door") == "new"
        assert take(w) == "conflict"
        assert w.answer_next()
        assert w.jobs._row(A, RID)["receipt_json"] is None
        assert w.jobs._row(A, RID)["kind"] == "answer"
        assert summary(cfg)["answers"] == 0
        assert w.jobs._counted(w.jobs.day(), A, "asked") == 1


def test_daily_limit_utc_and_denied_model_before_generation(setup):
    make, rt, cfg, calls, clock = setup
    cfg = replace(cfg, customers=(Customer("A", A, daily_questions=1), Customer("B", B, models=("other",))))
    clock[0] = 20000 * 86400 - 1
    with make(cfg) as w:
        for n, key in enumerate((A, A, B, A)):
            if n == 3:
                clock[0] += 1
            take(w, str(n) * 32, key)
            w.answer_next()
            w.deliver_next()
        assert [s.get("code") for _, _, s, _ in rt.rows] == [None, "meter_daily", "model_denied", None]
        assert summary(cfg)["answers"] == len(calls) == 2


def test_serial_for_one_account_parallel_across_accounts(setup):
    make, rt, cfg, _, clock = setup
    both = threading.Barrier(2, timeout=5)
    entered = []

    def chat(port, name, system, question, *args):
        entered.append(question)
        both.wait()
        model.record_usage(MODEL, {"prompt_eval_count": 12, "eval_count": 8})
        return "answer"

    with make(replace(cfg, model_parallel=3), chat) as w:
        take(w, text="first")
        take(w, "2" * 32, text="second")
        take(w, peer=B, text="other")
        assert w.answer_next() and w.answer_next() and not w.answer_next()
        deadline = time.monotonic() + 8
        while w._pending and time.monotonic() < deadline:
            w._collect()
            time.sleep(0.01)
        assert not w._pending and sorted(entered) == ["first", "other"]
        assert w.answer_next()
        assert w.jobs._row(A, "2" * 32)["code"] == "meter_exhausted"
        assert summary(cfg)["answers"] == summary(cfg, "B")["answers"] == 1


def test_concurrent_credit_ids_and_admin_during_active_job(setup):
    make, rt, cfg, *_ = setup
    with make() as w:
        take(w)

        def credit(n):
            return ledger.admin(cfg, "credit", partner="A", input_tokens=1, credit_id="payment-%s" % (n % 5))["applied"]

        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = [pool.submit(credit, n) for n in range(20)]
            w.answer_next()
            assert sum(f.result() for f in futures) == 5
        assert summary(cfg)["input_remaining"] == 11
        with pytest.raises(ValueError):
            ledger.admin(cfg, "credit", partner="B", input_tokens=1, credit_id="payment-1")


def test_limited_route_declines_before_charge_and_never_cuts_a_paid_answer(setup):
    make, rt, cfg, *_ = setup
    with make() as w:
        take(w)
        w._delivery_route = lambda peer: (None, 400)
        w.answer_next()
        assert w.jobs._row(A, RID)["code"] == "meter_route"
        assert summary(cfg)["answers"] == 0
        w._delivery_route = lambda peer: (None, None)
        take(w, "3" * 32)
        w.answer_next()
        assert summary(cfg)["answers"] == 1
        w.deliver_next()
        w._delivery_route = lambda peer: (None, 400)
        w.deliver_next()
        assert w.jobs._row(A, "3" * 32)["state"] == "failed"
        assert all(r[2]["kind"] == "error" for r in rt.rows)


def test_knowledge_miss_is_operator_text_no_debit(setup):
    make, rt, cfg, *_ = setup
    with make(generate=lambda *args: model.knowledge_miss("no source")) as w:
        take(w)
        w.answer_next()
        w.deliver_next()
        assert rt.rows[-1][1] == "no source" and "receipt" not in rt.rows[-1][2]
        assert summary(cfg)["answers"] == 0


def test_settlement_uses_one_timestamp_at_midnight_and_reports_helper_cost(setup, monkeypatch):
    make, rt, cfg, _, clock = setup

    def chat(*args):
        model.record_usage("helper", {"prompt_eval_count": 31, "eval_count": 14}, internal=True)
        model.record_usage(MODEL, {"prompt_eval_count": 2, "eval_count": 1})
        return "answer"

    with make(generate=chat) as w:
        take(w)
        original = receipt.issue

        def issue(*args):
            clock[0] += 1
            return original(*args)

        monkeypatch.setattr(receipt, "issue", issue)
        clock[0] = 20000 * 86400 - 1
        day = w.jobs.day()
        w.answer_next()
        assert day != w.jobs.day()
        assert w.jobs.db.execute("SELECT day FROM meter_answers").fetchone()[0] == day
        assert summary(cfg)["models"] == [{"model": MODEL, "input_used": 2, "output_used": 1,
                                          "internal_input": 31, "internal_output": 14, "answers": 1, "calls": 2}]


def test_no_receipt_is_opt_in_and_a_smaller_route_does_not_cut_paid_text(setup):
    make, rt, cfg, *_ = setup

    def chat(*args):
        model.record_usage(MODEL, {"prompt_eval_count": 2, "eval_count": 2})
        return "a" * 550

    with make(replace(cfg, receipts=False), chat) as w:
        take(w)
        w.answer_next()
        w._delivery_route = lambda peer: (None, 540)
        w.deliver_next()
        assert not rt.rows
        w._delivery_route = lambda peer: (None, 2000)
        assert take(w) == "resend"
        w.deliver_next()
        assert len(rt.rows[-1][1]) == 550 and "receipt" not in rt.rows[-1][2]
        assert summary(cfg)["answers"] == 1


def test_upgrade_from_unmetered_queue_never_resets_balances(setup):
    make, rt, cfg, *_ = setup
    with make(replace(cfg, metering=False, receipts=False, customers=())) as w:
        take(w)
        w.answer_next()
        assert not w.jobs.db.execute("SELECT 1 FROM sqlite_master WHERE name LIKE 'meter_%'").fetchall()
    with make() as w:
        assert w.deliver_next()
        assert summary(cfg)["answers"] == 0 and "receipt" not in rt.rows[0][2]
    with pytest.raises(JobsError, match="Initial"):
        with make(replace(cfg, customers=(Customer("A", A, 900, 8),))):
            pass

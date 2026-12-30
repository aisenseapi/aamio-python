"""Optional accounting for named routes. All writes share the queue's BEGIN IMMEDIATE.

A debit pays for one complete, saved generation. The answer, its optional receipt
and the debit either commit together or none does. Delivery attempts never debit.
Only the queue retains content. The ledger keeps spent ids after the queue prunes.
Work that ends without a debit is counted, so a nearly empty balance is no free ride.
"""

from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import time

from . import receipt
from .config import Customer, MAX_TOKENS
from .jobs import Jobs, JobsError, error_text

_TABLES = (
    """CREATE TABLE IF NOT EXISTS meter_accounts (
        peer TEXT PRIMARY KEY, initial_in INTEGER, initial_out INTEGER,
        balance_in INTEGER CHECK(balance_in >= 0), balance_out INTEGER CHECK(balance_out >= 0),
        used_in INTEGER NOT NULL DEFAULT 0, used_out INTEGER NOT NULL DEFAULT 0,
        answers INTEGER NOT NULL DEFAULT 0, short INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS meter_credits (
        credit_id TEXT PRIMARY KEY, peer TEXT NOT NULL, added_in INTEGER NOT NULL,
        added_out INTEGER NOT NULL, at INTEGER NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS meter_answers (
        peer TEXT NOT NULL, request_id TEXT NOT NULL, at INTEGER NOT NULL, day TEXT NOT NULL,
        model TEXT NOT NULL, tokens_in INTEGER NOT NULL, tokens_out INTEGER NOT NULL,
        internal_in INTEGER NOT NULL, internal_out INTEGER NOT NULL, calls INTEGER NOT NULL,
        PRIMARY KEY(peer, request_id))""",
    "CREATE INDEX IF NOT EXISTS meter_day ON meter_answers(peer, day)",
    """CREATE TABLE IF NOT EXISTS meter_unpaid (
        peer TEXT NOT NULL, day TEXT NOT NULL, count INTEGER NOT NULL, PRIMARY KEY(peer, day))""",
)
# A balance is hardly ever spent to exactly zero. After this many answers in a row that it could not pay for,
# the partner is refused before the model is asked, until a credit. A paid answer starts the count over.
SHORT_TRIES = 3


def customers(config):
    listed = {c.key: c for c in config.customers}
    return {key: listed.get(key, Customer(key, key)) for key in config.allowed_keys}


def _account(db, customer):
    row = db.execute("SELECT * FROM meter_accounts WHERE peer=?", (customer.key,)).fetchone()
    if row and (row["initial_in"], row["initial_out"]) != (customer.input_tokens, customer.output_tokens):
        raise JobsError("Initial token limits for %s differ from the ledger. Restore them and use credit for top-ups."
                        % customer.name)
    return row


def initialise(jobs, people):
    with jobs._write():
        # executescript() would commit before running the script.
        for sql in _TABLES:
            jobs.db.execute(sql)
        columns = {r["name"] for r in jobs.db.execute("PRAGMA table_info(jobs)")}
        if "receipt_json" not in columns:
            jobs.db.execute("ALTER TABLE jobs ADD COLUMN receipt_json TEXT")
        if "metered" not in columns:
            jobs.db.execute("ALTER TABLE jobs ADD COLUMN metered INTEGER NOT NULL DEFAULT 0")
        if "meter_work" not in columns:
            jobs.db.execute("ALTER TABLE jobs ADD COLUMN meter_work INTEGER NOT NULL DEFAULT 0")
        jobs.db.execute("CREATE INDEX IF NOT EXISTS meter_pending ON jobs(peer) WHERE meter_work=1")
        for customer in people.values():
            if _account(jobs.db, customer) is None:
                jobs.db.execute("INSERT INTO meter_accounts(peer,initial_in,initial_out,balance_in,balance_out) "
                                "VALUES(?,?,?,?,?)", (customer.key, customer.input_tokens, customer.output_tokens,
                                                      customer.input_tokens, customer.output_tokens))


def _today(db, peer, day, *, pending=True):
    """Paid and unpaid outcomes, plus one reserved place per unfinished question with model work."""
    used = db.execute("SELECT (SELECT count(*) FROM meter_answers WHERE peer=? AND day=?) + "
                      "coalesce((SELECT count FROM meter_unpaid WHERE peer=? AND day=?), 0)", (peer, day) * 2).fetchone()[0]
    if pending:
        used += db.execute("SELECT count(*) FROM jobs WHERE peer=? AND meter_work=1 AND state IN ('received','generating')",
                           (peer,)).fetchone()[0]
    return used


def unpaid(db, peer, day, code):
    """A final result after main model work. The queue owner is already in the result transaction."""
    db.execute("INSERT INTO meter_unpaid(peer,day,count) VALUES(?,?,1) "
               "ON CONFLICT(peer,day) DO UPDATE SET count=count+1", (peer, day))
    if code == "meter_exhausted":
        db.execute("UPDATE meter_accounts SET short=short+1 WHERE peer=?", (peer,))


def output_limit(jobs, customer):
    return _account(jobs.db, customer)["balance_out"]


def check(jobs, job, customer, incoming=1, outgoing=1, *, day=None):
    """A preliminary check before inference and a final check inside the debit transaction."""
    db = jobs.db
    if db.execute("SELECT 1 FROM meter_answers WHERE peer=? AND request_id=?",
                  (job["peer"], job["request_id"])).fetchone():
        return "meter_expired"
    row = _account(db, customer)
    if row is None:
        raise JobsError("Missing meter account")
    # Retrying this same question must be able to use its own reserved place.
    if customer.daily_questions is not None and _today(db, customer.key, day or jobs.day()) - job["meter_work"] >= customer.daily_questions:
        return "meter_daily"
    if (row["short"] >= SHORT_TRIES or (row["balance_in"] is not None and row["balance_in"] < incoming) or
            (row["balance_out"] is not None and row["balance_out"] < outgoing)):
        return "meter_exhausted"
    return None


def settle(jobs, job, customer, text, usage, signing_keys, fits, *, source=None):
    """Called by the queue owner, never by a generation thread. No network I/O inside fits."""
    peer, rid = job["peer"], job["request_id"]
    incoming, outgoing = usage.input_tokens, usage.output_tokens
    with jobs._write():
        current = jobs._row(peer, rid)
        if current is None or current["state"] != "generating" or current["question_sha"] != job["question_sha"]:
            raise JobsError("Cannot settle an inactive generation")
        now = jobs._now()
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        problem = None
        if not usage.model or any(type(n) is not int or not 0 <= n < 2**31 for n in (incoming, outgoing)):
            problem = "meter_unavailable"
        elif customer.models and usage.model not in customer.models:
            problem = "model_denied"
        else:
            problem = check(jobs, current, customer, incoming, outgoing, day=day)
        signed = None
        if not problem:
            row = _account(jobs.db, customer)
            left_in = None if row["balance_in"] is None else row["balance_in"] - incoming
            left_out = None if row["balance_out"] is None else row["balance_out"] - outgoing
            if signing_keys is not None:
                signed = receipt.issue(signing_keys, peer, rid, current["question_sha"], {
                    "model": usage.model, "input_tokens": incoming, "output_tokens": outgoing, "at": now,
                    "input_remaining": left_in, "output_remaining": left_out})
            if not fits(signed):
                problem = "meter_route"
        if problem:
            unpaid(jobs.db, peer, day, problem)
            return jobs._set(current, state="ready", answer=error_text(problem), kind="error", code=problem,
                             question=None, next_try_at=now, note=None, meter_work=0)
        jobs.db.execute("INSERT INTO meter_answers(peer,request_id,at,day,model,tokens_in,tokens_out,"
                        "internal_in,internal_out,calls) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (peer, rid, now, day, usage.model, incoming, outgoing,
                         usage.internal_input, usage.internal_output, usage.calls))
        jobs.db.execute("UPDATE meter_accounts SET balance_in=?, balance_out=?, used_in=used_in+?, "
                        "used_out=used_out+?, answers=answers+1, short=0 WHERE peer=?",
                        (left_in, left_out, incoming, outgoing, peer))
        return jobs._set(current, state="ready", answer=text, kind="answer", code=None, question=None,
                         answer_source=source, answer_model=usage.model if source else None,
                         next_try_at=now, note=None, metered=1, meter_work=0, receipt_json=json.dumps(signed) if signed else None)


def _credit(jobs, customer, credit_id, incoming, outgoing):
    if not isinstance(credit_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", credit_id):
        raise ValueError("Supply an id for this credit")
    if any(type(n) is not int or not 0 <= n <= MAX_TOKENS for n in (incoming, outgoing)) or not (incoming or outgoing):
        raise ValueError("A credit must add a positive whole number of tokens")
    with jobs._write():
        db = jobs.db
        prior = db.execute("SELECT peer,added_in,added_out FROM meter_credits WHERE credit_id=?", (credit_id,)).fetchone()
        if prior:
            if tuple(prior) != (customer.key, incoming, outgoing):
                raise ValueError("This credit id is already used for a different credit")
            return False
        row = _account(db, customer)
        for field, n in (("balance_in", incoming), ("balance_out", outgoing)):
            if n and row[field] is None:
                raise ValueError("Cannot add credit to an unlimited balance")
            if n and row[field] + n > MAX_TOKENS:
                raise ValueError("Credit exceeds the maximum balance")
        db.execute("INSERT INTO meter_credits(credit_id,peer,added_in,added_out,at) VALUES(?,?,?,?,?)",
                   (credit_id, customer.key, incoming, outgoing, jobs._now()))
        db.execute("UPDATE meter_accounts SET balance_in=balance_in+?, balance_out=balance_out+?, short=0 WHERE peer=?",
                   (incoming, outgoing, customer.key))
        return True


def _summary(db, customer, day, *, pending=False):
    row = _account(db, customer) if db else None
    models = []
    if row:
        models = [dict(item) for item in db.execute(
            "SELECT model, count(*) AS answers, sum(tokens_in) AS input_used, sum(tokens_out) AS output_used, "
            "sum(internal_in) AS internal_input, sum(internal_out) AS internal_output, sum(calls) AS calls "
            "FROM meter_answers WHERE peer=? GROUP BY model ORDER BY model", (customer.key,))]
    incoming = row["balance_in"] if row else customer.input_tokens
    outgoing = row["balance_out"] if row else customer.output_tokens
    short = row["short"] if row else 0
    today = _today(db, customer.key, day, pending=pending) if row else 0
    reason = None
    if customer.daily_questions is not None and today >= customer.daily_questions:
        reason = "daily_limit"
    elif incoming == 0:
        reason = "input_exhausted"
    elif outgoing == 0:
        reason = "output_exhausted"
    elif short >= SHORT_TRIES:
        reason = "unaffordable"
    return {"name": customer.name, "key": customer.key,
            "input_remaining": incoming, "output_remaining": outgoing,
            "input_used": row["used_in"] if row else 0, "output_used": row["used_out"] if row else 0,
            "answers": row["answers"] if row else 0, "models": models,
            "today": today, "daily_questions": customer.daily_questions,
            "blocked": reason is not None, "blocked_reason": reason, "consecutive_unaffordable": short}


def admin(config, command, *, partner=None, input_tokens=0, output_tokens=0, credit_id=None):
    """Local operator only. Inspect a consistent snapshot, without touching the runtime or starting the bot."""
    if not config.metering or command not in ("usage", "balance", "credit"):
        raise ValueError("Enable metering in the partner configuration first")
    people = customers(config)
    selected = [c for c in people.values() if partner is None or partner in (c.name, c.key)]
    if not selected or (command == "credit" and (partner is None or len(selected) != 1)):
        raise ValueError("Choose a configured partner by name or public key")
    result = {}
    if command == "credit":
        customer = selected[0]
        if (input_tokens and customer.input_tokens is None) or (output_tokens and customer.output_tokens is None):
            raise ValueError("Cannot add credit to an unlimited balance")
        with closing(Jobs(config.jobs_path)) as jobs:
            initialise(jobs, {customer.key: customer})
            result["applied"] = _credit(jobs, customer, credit_id, input_tokens, output_tokens)
    path = Path(config.jobs_path)
    day = time.strftime("%Y-%m-%d", time.gmtime())
    result["day"] = day
    if path.exists():
        # After a crash SQLite first undoes what was not finished, and a read-only connection may not. Nothing else is written.
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True, timeout=10)) as db:
            db.execute("PRAGMA query_only=ON")
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meter_accounts'").fetchone():
                # Reads before the upgraded worker first starts must leave the 0.3.0 schema alone.
                pending = any(r["name"] == "meter_work" for r in db.execute("PRAGMA table_info(jobs)"))
                result["customers"] = [_summary(db, c, day, pending=pending) for c in selected]
                return result
    result["customers"] = [_summary(None, c, day) for c in selected]
    return result

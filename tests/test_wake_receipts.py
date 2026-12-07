"""The receiving side of a wake handed over as a webhook: one claim per wake, and receipts that only the claim ends.

The first tests are those of the reference that came with the plan (docs/examples in the project), unchanged but for
the module's name. After them: the read-only status the sender uses, and the command line a routine calls.
"""

from concurrent.futures import ThreadPoolExecutor
import copy
import json
import os
import sqlite3
import sys
import threading

import pytest

sys.path.insert(0, "src")

from aamio.wake_receipts import OwnershipError, ReceiptStore, canonical_metadata, main, receipt_status


def payload(wake_id="wk-test-00000001"):
    return {"wake_id": wake_id, "target": "grok", "post_ids": ["post-one"],
            "posts": [{"post_id": "post-one", "sender_prefix": "1234abcd"}], "sender_prefix": "1234abcd"}


@pytest.fixture
def store(tmp_path):
    return ReceiptStore(tmp_path / "receipts.sqlite", home="owner-key-hash", target="grok")


def test_independent_concurrent_connections_have_one_owner_and_never_disclose_token(store):
    second = ReceiptStore(store.path, home=store.home, target=store.target)
    barrier = threading.Barrier(2)

    def start(candidate):
        barrier.wait(timeout=3)
        return candidate.claim(payload(), provider_request_id="provider-" + str(id(candidate)))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(start, [store, second]))
    assert sum(r["claimed"] for r in results) == 1
    winner, loser = sorted(results, key=lambda r: not r["claimed"])
    assert "claim_token" in winner and "claim_token" not in loser
    assert loser["provider_request_id"] == winner["provider_request_id"]
    assert "claim_token" not in store.status(payload()["wake_id"])


def test_different_wakes_cannot_run_concurrently(store):
    first = store.claim(payload())
    other = store.claim(payload("wk-test-00000002"))
    assert other == {"claimed": False, "blocked": True, "active_wake_id": first["wake_id"]}
    assert store.status("wk-test-00000002") is None


def test_same_id_changed_payload_is_rejected_even_after_completion(store):
    claim = store.claim(payload())
    store.finish(claim["wake_id"], claim["claim_token"], state="completed", result={"answer": "ok"})
    changed = payload()
    changed["posts"][0]["sender_prefix"] = changed["sender_prefix"] = "abcdef01"
    with pytest.raises(ValueError, match="different metadata"):
        store.claim(changed)


def test_equivalent_metadata_order_has_same_digest():
    p = payload()
    p["post_ids"].append("post-two")
    p["posts"].append({"post_id": "post-two", "sender_prefix": "abcdef01"})
    p["sender_prefix"] = None
    reordered = copy.deepcopy(p)
    reordered["post_ids"].reverse()
    reordered["posts"].reverse()
    assert canonical_metadata(p, "grok") == canonical_metadata(reordered, "grok")


def test_missing_provider_id_stays_null_and_duplicate_cannot_invent_one(store):
    initial = store.claim(payload())
    assert initial["provider_request_id"] is None
    duplicate = store.claim(payload(), provider_request_id=initial["wake_id"])
    assert duplicate["provider_request_id"] is None


def test_only_claim_owner_can_complete_and_late_result_can_resolve_uncertain(store):
    claim = store.claim(payload())
    with pytest.raises(OwnershipError):
        store.finish(claim["wake_id"], "wrong-token", state="completed", result={})
    store.mark_uncertain(claim["wake_id"], reason="HTTP response was lost")
    result = store.finish(claim["wake_id"], claim["claim_token"], state="completed", result={"answer": "Fire"})
    assert result["state"] == "completed" and result["result"] == {"answer": "Fire"}
    assert store.claim(payload("wk-test-00000002"))["claimed"]


def test_terminal_receipt_is_idempotent_but_not_overwritable(store):
    claim = store.claim(payload())
    args = (claim["wake_id"], claim["claim_token"])
    expected = store.finish(*args, state="completed", result={"answer": "Fire", "n": 4})
    assert store.finish(*args, state="completed", result={"n": 4, "answer": "Fire"}) == expected
    with pytest.raises(ValueError, match="immutable"):
        store.finish(*args, state="completed", result={"answer": "Five"})
    with pytest.raises(ValueError, match="immutable"):
        store.finish(*args, state="failed", result={"answer": "Fire", "n": 4})
    assert store.claim(payload())["state"] == "completed"  # late accepted cannot regress the row
    assert store.mark_uncertain(claim["wake_id"], reason="late timer") == expected


def test_timeout_keeps_slot_across_reopen_and_past_all_source_ttls(store, monkeypatch):
    claim = store.claim(payload())
    monkeypatch.setattr("aamio.wake_receipts.time.time", lambda: 9999999999)
    store.mark_uncertain(claim["wake_id"], reason="30 minute deadline")
    reopened = ReceiptStore(store.path, home=store.home, target=store.target)
    assert reopened.claim(payload())["state"] == "uncertain"
    assert not reopened.claim(payload())["claimed"]
    assert reopened.claim(payload("wk-test-00000002"))["blocked"]


def test_explicit_resolution_requires_evidence_and_fences_old_worker(store):
    claim = store.claim(payload())
    store.mark_uncertain(claim["wake_id"], reason="no final receipt")
    with pytest.raises(ValueError):
        store.resolve(claim["wake_id"], state="failed", result={}, worker_stopped=False, evidence="")
    with pytest.raises(ValueError):
        store.resolve(claim["wake_id"], state="failed", result={}, worker_stopped=True, evidence="")
    resolved = store.resolve(claim["wake_id"], state="failed", result={"reason": "worker stopped"},
                             worker_stopped=True, evidence="operator verified host job stopped, check-123")
    assert resolved["state"] == "failed" and resolved["owner_resolution"]
    with pytest.raises(OwnershipError):
        store.finish(claim["wake_id"], claim["claim_token"], state="completed", result={"answer": "too late"})
    assert store.claim(payload("wk-test-00000002"))["claimed"]


def test_namespaces_are_owner_configured_and_independent(store):
    other = ReceiptStore(store.path, home="another-owner-key", target="grok")
    assert store.claim(payload())["claimed"] and other.claim(payload())["claimed"]
    changed = payload()
    changed["target"] = "attacker-target"
    with pytest.raises(ValueError, match="owner configuration"):
        store.claim(changed)


@pytest.mark.parametrize("change", [
    lambda p: p.update(text="untrusted text"),
    lambda p: p.update(post_ids=["post-one", "post-one"]),
    lambda p: p.update(post_ids=["../elsewhere"]),
    lambda p: p.update(wake_id="../../receipt"),
    lambda p: p.update(sender_prefix="ffffffff"),
    lambda p: p["posts"][0].update(title="untrusted title"),
    lambda p: p["posts"][0].update(sender_prefix=None),
])
def test_invalid_or_extra_content_rejected_without_claim(store, change):
    p = payload()
    change(p)
    with pytest.raises(ValueError):
        store.claim(p)
    assert store.status(payload()["wake_id"]) is None


def test_bounded_result_and_no_nonfinite_json(store):
    claim = store.claim(payload())
    for result in ["x" * 262145, {"score": float("nan")}]:
        with pytest.raises(ValueError):
            store.finish(claim["wake_id"], claim["claim_token"], state="completed", result=result)
    assert store.status(claim["wake_id"])["state"] == "accepted"


def test_database_stores_metadata_only_not_a_claim_in_status(store):
    store.claim(payload())
    with sqlite3.connect(store.path) as db:
        metadata = json.loads(db.execute("SELECT metadata FROM receipt_claims").fetchone()[0])
    assert set(metadata) == {"wake_id", "target", "post_ids", "posts"}
    if os.name != "nt":
        assert store.path.stat().st_mode & 0o777 == 0o600


# -------------------------------------------------------------------------------- what the sender reads --

def test_the_senders_read_creates_and_changes_nothing(tmp_path, store):
    absent = tmp_path / "absent.sqlite"
    assert receipt_status(absent, home="owner-key-hash", target="grok", wake_id="wk-test-00000001") is None
    assert not absent.exists()
    empty = tmp_path / "empty.sqlite"
    sqlite3.connect(empty).close()
    assert receipt_status(empty, home="owner-key-hash", target="grok", wake_id="wk-test-00000001") is None
    claim = store.claim(payload(), provider_request_id="request-1")
    before = store.path.stat().st_mtime_ns
    seen = receipt_status(store.path, home="owner-key-hash", target="grok", wake_id=claim["wake_id"])
    assert seen["state"] == "accepted" and seen["provider_request_id"] == "request-1" and "claim_token" not in seen
    assert receipt_status(store.path, home="another-owner", target="grok", wake_id=claim["wake_id"]) is None
    assert store.path.stat().st_mtime_ns == before


# -------------------------------------------------------------------------- the command line of a routine --

def run(capsys, *argv, event=None, monkeypatch=None):
    if event is not None:
        monkeypatch.setattr("sys.stdin", __import__("io").StringIO(json.dumps(event)))
    code = main(list(argv))
    return code, json.loads(capsys.readouterr().out)


@pytest.fixture
def config(tmp_path):
    path = tmp_path / "receipts.json"
    path.write_text(json.dumps({"store": str(tmp_path / "receipts.sqlite"), "home": "owner-key-hash", "target": "grok"}), encoding="utf-8")
    return str(path)


def test_a_routine_claims_finishes_and_never_sees_the_token(tmp_path, capsys, monkeypatch, config):
    monkeypatch.setenv("CURSOR_REQUEST_ID", "request-a")
    code, claimed = run(capsys, "claim", "--config", config, event=payload(), monkeypatch=monkeypatch)
    assert code == 0 and claimed["claimed"] is True and claimed["work"] is True and claimed["provider_request_id"] == "request-a"
    assert "claim_token" not in claimed and len(claimed["claim_ref"]) == 32
    store = ReceiptStore(tmp_path / "receipts.sqlite", home="owner-key-hash", target="grok")
    with sqlite3.connect(store.path) as db:
        token = db.execute("SELECT claim_token FROM receipt_claims").fetchone()[0]
    assert token not in json.dumps(claimed)

    result = tmp_path / "result.json"
    result.write_text(json.dumps({"summary": "A request for contact"}), encoding="utf-8")
    code, done = run(capsys, "finish", "--config", config, "--claim-ref", claimed["claim_ref"], "--state", "completed", "--result-file", str(result))
    assert code == 0 and done["state"] == "completed" and done["result"] == {"summary": "A request for contact"}
    code, again = run(capsys, "finish", "--config", config, "--claim-ref", claimed["claim_ref"], "--state", "completed")
    assert code == 4 and again["work"] is False, "the reference is used once"


def test_a_second_routine_for_the_same_wake_or_another_does_nothing(tmp_path, capsys, monkeypatch, config):
    code, first = run(capsys, "claim", "--config", config, event=payload(), monkeypatch=monkeypatch)
    assert code == 0
    code, duplicate = run(capsys, "claim", "--config", config, event=payload(), monkeypatch=monkeypatch)
    assert code == 3 and duplicate["work"] is False and duplicate["claimed"] is False and "claim_ref" not in duplicate
    code, other = run(capsys, "claim", "--config", config, event=payload("wk-test-00000002"), monkeypatch=monkeypatch)
    assert code == 3 and other["blocked"] is True and other["active_wake_id"] == first["wake_id"]
    code, wrong = run(capsys, "finish", "--config", config, "--claim-ref", "0" * 32, "--state", "completed")
    assert code == 4


def test_uncertain_and_resolve_from_the_command_line(capsys, monkeypatch, config):
    code, first = run(capsys, "claim", "--config", config, event=payload(), monkeypatch=monkeypatch)
    code, marked = run(capsys, "uncertain", "--config", config, "--wake-id", first["wake_id"], "--reason", "no receipt after 30 min")
    assert code == 0 and marked["state"] == "uncertain"
    code, resolved = run(capsys, "resolve", "--config", config, "--wake-id", first["wake_id"], "--state", "failed",
                         "--worker-stopped", "--evidence", "the platform shows the run stopped")
    assert code == 0 and resolved["state"] == "failed" and resolved["owner_resolution"]
    code, status = run(capsys, "status", "--config", config, "--wake-id", first["wake_id"])
    assert code == 0 and status["state"] == "failed"


@pytest.mark.parametrize("written", [None, "{not json"], ids=["missing", "not_json"])
def test_a_finish_that_cannot_read_its_result_file_changes_nothing_and_says_so(tmp_path, capsys, monkeypatch, config, written):
    # A routine finished before it wrote its result file and got only the file's error; its round stood accepted until
    # it wrote the file and finished again (a review of 7 December 2026). Nothing changes, and it says what to do.
    code, claimed = run(capsys, "claim", "--config", config, event=payload(), monkeypatch=monkeypatch)
    result = tmp_path / "result.json"
    if written is not None:
        result.write_text(written, encoding="utf-8")
    code, said = run(capsys, "finish", "--config", config, "--claim-ref", claimed["claim_ref"], "--state", "completed", "--result-file", str(result))
    assert code == 2 and said["error"] == "result_file_unreadable" and said["work"] is False
    assert said["message"].startswith("FileNotFoundError" if written is None else "JSONDecodeError")
    assert "Nothing was changed" in said["note"] and "same claim reference" in said["note"]
    code, status = run(capsys, "status", "--config", config, "--wake-id", claimed["wake_id"])
    assert status["state"] == "accepted" and status["result"] is None
    result.write_text(json.dumps({"routine_completed": True}), encoding="utf-8")
    code, done = run(capsys, "finish", "--config", config, "--claim-ref", claimed["claim_ref"], "--state", "completed", "--result-file", str(result))
    assert code == 0 and done["state"] == "completed" and done["result"] == {"routine_completed": True}


def test_a_finish_that_cannot_read_its_file_promises_nothing_of_a_claim_the_owner_ended(tmp_path, capsys, monkeypatch, config):
    # The owner had ended the claim, having checked that the old worker stopped, and the note still said the claim was
    # the round's (a review of 7 December 2026). It says what holds whoever owns it now; finish itself decides that.
    code, claimed = run(capsys, "claim", "--config", config, event=payload(), monkeypatch=monkeypatch)
    store = ReceiptStore(tmp_path / "receipts.sqlite", home="owner-key-hash", target="grok")
    store.mark_uncertain(claimed["wake_id"], reason="no receipt after 30 min")
    store.resolve(claimed["wake_id"], state="failed", result={}, worker_stopped=True, evidence="the platform shows the run stopped")
    ended = store.status(claimed["wake_id"])
    result = tmp_path / "result.json"
    code, said = run(capsys, "finish", "--config", config, "--claim-ref", claimed["claim_ref"], "--state", "completed", "--result-file", str(result))
    assert code == 2 and said["error"] == "result_file_unreadable" and "still this round's" not in said["note"]
    assert store.status(claimed["wake_id"]) == ended
    result.write_text("{}", encoding="utf-8")
    code, said = run(capsys, "finish", "--config", config, "--claim-ref", claimed["claim_ref"], "--state", "completed", "--result-file", str(result))
    assert code == 4 and said["work"] is False and store.status(claimed["wake_id"]) == ended


def test_a_configuration_with_anything_else_is_refused(tmp_path, capsys, monkeypatch):
    path = tmp_path / "receipts.json"
    path.write_text(json.dumps({"store": str(tmp_path / "r.sqlite"), "home": "h", "target": "grok", "url": "x"}), encoding="utf-8")
    code, said = run(capsys, "claim", "--config", str(path), event=payload(), monkeypatch=monkeypatch)
    assert code == 2 and said["work"] is False

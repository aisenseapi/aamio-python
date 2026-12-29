"""Two temporary homes with real signing, sealing and LAN on loopback.

Run with AAMIO_OLLAMA_TEST_MODEL set to an already installed local tag to add a real inference.
Only the model at 127.0.0.1:11434 is used. No download, public poke or operator home.
"""

from dataclasses import replace
import json
import os

import pytest

from test_ollama_worker import fake, lan_env, pair, until
from aamio_ollama import ledger, model, protocol, receipt
from aamio_ollama.config import Customer


@pytest.mark.parametrize("live", [False] + ([True] if os.getenv("AAMIO_OLLAMA_TEST_MODEL") else []))
def test_two_homes_retry_saved_answer_and_receipt_on_lan(pair, fake, monkeypatch, live):
    p = pair()
    tag = os.environ["AAMIO_OLLAMA_TEST_MODEL"] if live else "test:1b"
    fake.raw = json.dumps({"message": {"role": "assistant", "content": "33"}, "done": True,
                           "eval_count": 2, "prompt_eval_count": 24}).encode()
    p.config = replace(p.config, model=tag, ollama_port=11434 if live else fake.port, model_timeout=60,
                       metering=True, receipts=True, think=False if live else None, temperature=0, num_predict=32,
                       customers=(Customer("test", p.a_key, 5000, 50, 1, (tag,)),))
    measured = []
    call = model._call

    def observe(port, method, path, payload, timeout):
        status, raw = call(port, method, path, payload, timeout)
        if path == "/api/chat":
            value = json.loads(raw)
            measured.append((value["prompt_eval_count"], value["eval_count"]))
        return status, raw

    monkeypatch.setattr(model, "_call", observe)
    p.start()
    question = "Reply with only the number. What is 14 plus 19?"
    reply = p.ask(question, wait=90 if live else 40)
    assert reply and reply["kind"] == "answer" and reply["via"] == "lan", (reply, p.lines)
    assert reply["text"].strip() == "33" and reply["re"] in reply["asked_as"]
    signed = reply["receipt"]
    assert receipt.verify(signed, p.b_key, p.a_key, reply["id"], protocol.question_sha(question))
    assert measured == [(signed["input_tokens"], signed["output_tokens"])]
    until(lambda: p.job(reply["id"]).get("state") == "delivered", what=p.lines)
    p.halt()
    p.start()
    repeated = p.ask(question, request_id=reply["id"])
    assert repeated and repeated["receipt"] == signed and repeated["text"] == reply["text"]
    refused = p.ask("Do you have time for another?")
    assert refused and refused["code"] == "meter_daily" and "receipt" not in refused
    account, = ledger.admin(p.config, "usage")["customers"]
    assert account["answers"] == len(measured) == 1
    assert account["input_remaining"] == 5000 - measured[0][0]
    assert account["output_remaining"] == 50 - measured[0][1]
    print("model=%s input=%d output=%d calls=1 signed=true restart=true same_receipt=true daily=denied" %
          (tag, *measured[0]))

"""Local, incremental reception. These tests never access audio devices or services."""

import array
import functools
import io
import json
from pathlib import Path
import sys
import wave

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "addons/earshot/src"))
from aamio_earshot import audio, codec, live, live_input, process  # noqa: E402

CASES = json.loads(Path(__file__).with_name("card_vectors.json").read_text("utf-8"))["proof"]["cases"]
GOOD = next(v for v in CASES if v["id"] == "valid")
BAD = next(v for v in CASES if v["id"] == "wrong_signer")
NOW = GOOD["now"]


def forbidden(*args, **kwargs):
    pytest.fail("unexpected audio device, file recorder or service call")


@pytest.fixture(autouse=True)
def guard(monkeypatch):
    monkeypatch.setattr(live_input, "capture", forbidden)
    for module, name in [(audio, "record"), (audio, "play"), (process.service, "encode"), (process.service, "decode")]:
        monkeypatch.setattr(module, name, forbidden)


@functools.lru_cache(None)
def sound(mode="audible"):
    return codec.encode_after(GOOD["card"].encode(), GOOD["proof"].encode(), mode)


def inject(monkeypatch, wav, observe=None):
    def capture(seconds, on_chunk):
        with wave.open(io.BytesIO(wav)) as w:
            rate = w.getframerate()
            assert (w.getnchannels(), w.getsampwidth()) == (1, 2)
            while w.tell() < min(seconds * rate, w.getnframes()):
                samples = array.array("h", w.readframes(rate // 10))
                if sys.byteorder != "little":
                    samples.byteswap()
                done = on_chunk(rate, samples)
                if observe:
                    observe(w.tell() / rate, done)
                if done:
                    break
            return w.tell() / rate
    monkeypatch.setattr(live_input, "capture", capture)


def ask(kind="command", short="listen", clock=lambda: NOW, **args):
    return process.handle({"aamio_addon": 2, "kind": kind, "aamio": {"contact": 1},
                           "name": short if kind == "command" else "aamio_addon_earshot_" + short,
                           "arguments": dict({"mode": "auto", "engine": "live", "seconds": 40}, **args)},
                          clock=clock)["result"]


def packet(text, start=0, end=14):
    return dict(data=text.encode(), corrected_bits=0, start=start, end=end)


def test_live_matches_recorded_decode_and_shows_progress_before_proof(monkeypatch, capsys):
    events = []

    def observe(at, done):
        for line in capsys.readouterr().err.splitlines():
            events.append((at, done, line))

    inject(monkeypatch, sound(), observe)
    result = ask()
    assert [(done, line) for _, done, line in events] == [(False, "earshot-live: listening"),
                                                        (False, "earshot-live: unverified")]
    assert events[0][0] < events[1][0] < result["recorded_seconds"] < 32
    assert result["signature"] == "verified" and result["engine"] == "live"
    assert result["signed"] == {"card": GOOD["card"], "proof": GOOD["proof"]}
    legacy = process._heard(sound(), "auto", "command", forbidden, NOW, "local", core={"contact": 1})
    for field in ("status", "protocol", "card", "signed", "signature", "signed_by", "knock", "mode"):
        assert legacy[field] == result[field]


def test_tool_reads_high_then_ultrasound_silently(monkeypatch, capsys):
    inject(monkeypatch, sound("high"))
    result = ask(kind="tool", mode="high")
    assert result["signature"] == "verified" and result["mode"] == "high"
    assert capsys.readouterr() == ("", "")


def test_partial_proof_at_timeout_never_verifies(monkeypatch):
    inject(monkeypatch, sound())
    result = ask(seconds=23)
    assert result["recorded_seconds"] == 23
    assert result["signature"] == "unverified"
    assert "signed" not in result and "signed_by" not in result


def test_first_card_is_pinned_and_a_foreign_proof_does_not_block_the_right_one():
    seen = []
    listener = live.Listener("auto", lambda: NOW, seen.append)
    assert not listener.accept("high", packet(GOOD["proof"]))
    assert not listener.accept("audible", packet(GOOD["card"]))
    assert not listener.accept("audible", packet(GOOD["card"].replace("field", "shed"), 15, 29))
    assert not listener.accept("ultrasound", packet(GOOD["proof"], 15, 29))
    assert not listener.accept("high", packet(GOOD["proof"], 13, 27))
    assert listener.proof is None
    assert not listener.accept("high", packet(BAD["proof"], 15, 29))
    assert listener.accept("high", packet(GOOD["proof"], 30, 44))
    assert listener.proof == GOOD["proof"] and seen == ["unverified"]


def test_wrong_signature_is_reported_without_signed_card(monkeypatch):
    def foreign(seconds, consume):
        listener = consume.__self__
        assert not listener.accept("audible", packet(GOOD["card"]))
        assert not listener.accept("high", packet(BAD["proof"], 15, 29))
        return seconds
    monkeypatch.setattr(live_input, "capture", foreign)
    result = ask()
    assert result["signature"] == "invalid_proof"
    assert "signed" not in result and "signed_by" not in result


@pytest.mark.parametrize("band,text", [("audible", GOOD["card"].split("&k=")[0]), ("ultrasound", GOOD["card"])])
def test_no_possible_proof_finishes_at_once(band, text):
    listener = live.Listener(band, lambda: NOW, forbidden)
    assert listener.accept(band, packet(text))
    assert listener.proof is None


EXPIRES = 2000000000  # the time on GOOD["card"]


def test_expiry_on_close_wins_over_good_signature(monkeypatch):
    now = [NOW]

    def capture(seconds, consume):
        listener = consume.__self__
        assert not listener.accept("audible", packet(GOOD["card"]))
        assert listener.accept("high", packet(GOOD["proof"], 15, 29))
        now[0] = EXPIRES + process.SKEW + 1
        return 30

    monkeypatch.setattr(live_input, "capture", capture)
    result = ask(clock=lambda: now[0])
    assert result["status"] == "expired" and result["reason"] == "card_expired"
    assert {"signed", "knock", "next", "card", "signature"}.isdisjoint(result)


@pytest.mark.parametrize("after,status", [(0, "heard"), (process.SKEW, "heard"), (process.SKEW + 1, "expired")])
def test_live_turns_a_card_down_when_a_recording_would(monkeypatch, after, status):
    """The same allowance for two clocks as decode: a card is expired only SKEW seconds after its time."""
    def capture(seconds, consume):
        listener = consume.__self__
        # An expired card ends listening at once; one within the allowance waits for its proof.
        if not listener.accept("audible", packet(GOOD["card"])):
            assert listener.accept("high", packet(GOOD["proof"], 15, 29))
        return 30

    monkeypatch.setattr(live_input, "capture", capture)
    result = ask(clock=lambda: EXPIRES + after)
    assert result["status"] == status
    decoded = process._heard(sound(), "auto", "command", forbidden, EXPIRES + after, "local", core={"contact": 1})
    assert decoded["status"] == status
    if status == "heard":
        assert result["signature"] == decoded["signature"] == "verified"


def test_expired_card_does_not_wait_for_a_proof():
    listener = live.Listener("auto", lambda: EXPIRES + process.SKEW + 1, forbidden)
    assert listener.accept("audible", packet(GOOD["card"]))
    assert listener.expired(EXPIRES - 1)


def test_a_card_within_the_allowance_still_waits_for_its_proof():
    seen = []
    listener = live.Listener("auto", lambda: EXPIRES + process.SKEW, seen.append)
    assert not listener.accept("audible", packet(GOOD["card"]))
    assert not listener.expired(EXPIRES + process.SKEW) and seen == ["unverified"]


def test_silence_and_unrelated_audio_are_distinct(monkeypatch):
    def silence(seconds, consume):
        assert not consume(48000, array.array("h", [0]) * 4800)
        return seconds
    monkeypatch.setattr(live_input, "capture", silence)
    assert ask()["status"] == "nothing_heard"
    inject(monkeypatch, codec.encode(b"not our card"))
    result = ask()
    assert result["status"] == "not_understood" and "not our card" not in str(result)


def test_device_failure_is_final(monkeypatch):
    def fail(*args):
        raise audio.Unavailable("recorder_overflow", "Too slow.")
    monkeypatch.setattr(live_input, "capture", fail)
    assert ask()["reason"] == "recorder_overflow"


@pytest.mark.parametrize("args", [{"seconds": 4}, {"seconds": 41}, {"mode": "other"},
                                  {"short": "decode"}, {"short": "broadcast"}])
def test_invalid_request_never_opens_microphone(args):
    assert ask(**args)["status"] == "invalid"

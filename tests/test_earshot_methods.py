"""The additional wire methods must preserve the exact card, proof and local-only choice."""

import array
import base64
import functools
import io
import json
from pathlib import Path
import sys
import wave

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "addons/earshot/src"))
from aamio_earshot import audio, codec, live_input, method_tx, process, service  # noqa: E402

CASES = json.loads(Path(__file__).with_name("card_vectors.json").read_text("utf8"))["proof"]["cases"]
GOOD = next(v for v in CASES if v["id"] == "valid")
BAD = next(v for v in CASES if v["id"] == "wrong_signer")
CARD, PROOF, NOW = GOOD["card"], GOOD["proof"], GOOD["now"]
METHODS = ("chirp", "afsk", "ook")


def blocked(*args, **kwargs):
    pytest.fail("unexpected use of network or physical device")


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for obj, key in [(audio, "record"), (audio, "play"), (live_input, "capture"), (service, "_post")]:
        monkeypatch.setattr(obj, key, blocked)


def ask(command, kind="command", **args):
    name = command if kind == "command" else "aamio_addon_earshot_" + command.replace("-", "_")
    return process.handle({"aamio_addon": 2, "kind": kind, "name": name, "arguments": args,
                           "aamio": {"contact": 1}}, clock=lambda: NOW)["result"]


def mock_capture(monkeypatch, wav):
    def capture(seconds, on_chunk):
        with wave.open(io.BytesIO(wav)) as w:
            rate = w.getframerate()
            for i in range(seconds * 10):
                buf = array.array("h", w.readframes(rate // 10).ljust(rate // 5, b"\0"))
                if sys.byteorder != "little":
                    buf.byteswap()
                if on_chunk(rate, buf):
                    break
        return (i + 1) / 10
    monkeypatch.setattr(live_input, "capture", capture)


@functools.lru_cache(None)
def signed(method, proof=PROOF, mode="audible"):
    return method_tx.encode_after(CARD.encode(), proof.encode(), mode, method)


@pytest.mark.parametrize("method", METHODS)
def test_local_broadcast_and_tool_read_preserve_card(tmp_path, method):
    path = tmp_path / "test.wav"
    out = ask("broadcast", address="k7rq2m4xw5tbz3yd6ena", name="room",
              engine="local", method=method, out=str(path))
    assert out["method"] == method and path.is_file()
    result = ask("decode", kind="tool", file=str(path), engine="local", method=method)
    assert result["status"] == "heard" and result["card"]["name"] == "room"
    assert result["signature"] == "unverified" and "signed" not in result
    assert result["method"] == method and result["integrity"] == "crc32"


@pytest.mark.parametrize("method", ["chirp", "afsk"])
@pytest.mark.parametrize("mode", ["audible", "high"])
def test_two_frames_in_sequence_on_adjacent_bands(tmp_path, method, mode):
    path = tmp_path / "both.wav"
    out = ask("broadcast-signed", card=CARD, proof=PROOF, mode=mode, method=method, out=str(path))
    assert out["duration_seconds"] == pytest.approx(22.8)
    assert path.read_bytes() == signed(method, mode=mode)
    decoded = ask("decode", file=str(path), method=method, engine="local", mode=mode)
    assert decoded["method"] == method and decoded["mode"] == mode
    assert decoded["signature"] == "verified" and decoded["signed"] == dict(card=CARD, proof=PROOF)


@pytest.mark.parametrize("method", ["chirp", "afsk"])
def test_complete_live_pair_stops_early(monkeypatch, capsys, method):
    mock_capture(monkeypatch, signed(method))
    answer = ask("listen", engine="live", method=method, seconds=40)
    assert answer["engine"] == "live" and answer["signature"] == "verified"
    assert answer["method"] == method and 22 < answer["recorded_seconds"] < 23
    assert capsys.readouterr().err.splitlines() == ["earshot-live: listening", "earshot-live: unverified"]


def test_live_mcp_does_not_verify_half_a_proof(monkeypatch, capsys):
    mock_capture(monkeypatch, signed("afsk"))
    result = ask("listen", kind="tool", engine="live", method="afsk", seconds=17, mode="audible")
    assert result["signature"] == "unverified" and "signed" not in result
    assert capsys.readouterr() == ("", "")


def test_ook_fits_one_card_and_rejects_an_overlong_pair(monkeypatch, tmp_path):
    wav = method_tx.encode(CARD.encode(), "audible", "ook")
    mock_capture(monkeypatch, wav)
    assert ask("listen", engine="live", method="ook", seconds=23, mode="audible")["signature"] == "unverified"
    path = tmp_path / "should-not-exist.wav"
    out = ask("broadcast-signed", card=CARD, proof=PROOF, method="ook", out=str(path))
    assert out["reason"] == "signed_audio_too_long" and not path.exists()


@pytest.mark.parametrize("case", ["early", "wrong_band", "wrong_method", "wrong_signature"])
def test_unrelated_proofs_do_not_authorize_a_signed_contact(case):
    first = method_tx.encode(CARD.encode(), "audible", "chirp")[44:]
    proof = BAD["proof"] if case == "wrong_signature" else PROOF
    second = method_tx.encode(proof.encode(), "ultrasound" if case == "wrong_band" else "high",
                              "afsk" if case == "wrong_method" else "chirp")[44:]
    wav = codec.wav(second + first if case == "early" else first + second)
    result = process._heard(wav, "audible", "command", blocked, NOW, "local", method="chirp")
    assert result["signature"] == ("invalid_proof" if case == "wrong_signature" else "unverified")
    assert "signed" not in result and "signed_by" not in result


def test_unset_cli_option_keeps_the_original_method():
    assert process._method({}) == process._method({"method": None}) == "fsk"


def test_an_empty_method_is_fsk_as_an_empty_mode_or_engine_is_their_default(tmp_path):
    # The same in the Node and PHP editions, which take an empty value as not given for every option.
    assert process._method({"method": ""}) == "fsk"
    path = tmp_path / "empty.wav"
    out = ask("broadcast", address="k7rq2m4xw5tbz3yd6ena", name="room", engine="local", method="", mode="", out=str(path))
    assert out["mode"] == "audible" and "method" not in out and path.is_file()
    result = ask("decode", kind="tool", file=str(path), engine="local", method="")
    assert result["status"] == "heard" and result["card"]["name"] == "room" and "method" not in result


@pytest.mark.parametrize("method", ["morse", "dtmf", "auto", "../fsk", " ", "FSK", []])
def test_invalid_method_never_records_sends_or_plays(method):
    for cmd in ["broadcast", "broadcast-signed", "listen", "decode"]:
        assert ask(cmd, method=method)["reason"] == "invalid_method"
    with pytest.raises(service.Refused):
        service.decode(b"unused", "auto", method=method)


def answer_for(method):
    return dict(text=CARD, data_base64=base64.b64encode(CARD.encode()).decode(), byte_length=len(CARD),
                protocol=f"aisense-audio-{method}-v1", method=method, mode="audible", integrity="crc32",
                corrected_bits=0)


@pytest.mark.parametrize("method", METHODS)
def test_official_api_shape_and_remote_card(monkeypatch, method):
    wav = method_tx.encode(CARD.encode(), "audible", method)

    def post(path, body, content_type, limit, opener):
        if path == "/audio_encode":
            assert json.loads(body) == dict(data=CARD, input_encoding="utf8", mode="audible", method=method)
            return 200, {}, wav
        assert path == "/audio_decode/auto/" + method and content_type == "audio/wav" and body == wav
        return 200, {}, json.dumps(answer_for(method)).encode()

    monkeypatch.setattr(service, "_post", post)
    assert process._make_sound(CARD, "audible", "aisense", service.encode, method) == (wav, "aisense", None)
    got = process._heard(wav, "auto", "command", service.decode, NOW, "aisense", method=method)
    assert got["engine"] == "aisense" and got["signature"] == "unverified"


@pytest.mark.parametrize("change", [dict(integrity="none"), dict(method="ook"), dict(mode="high"),
                                   dict(protocol="aisense-audio-v2"), dict(data_base64="!"), dict(text="different"),
                                   dict(byte_length=3)])
def test_no_trust_in_inconsistent_service_response(monkeypatch, change):
    data = dict(answer_for("chirp"), **change)
    monkeypatch.setattr(service, "_post", lambda *a: (200, {}, json.dumps(data).encode()))
    with pytest.raises(service.Unreachable, match="did not match"):
        service.decode(b"unused", "audible", method="chirp")


def test_service_failure_preserves_the_requested_method_and_warns():
    def failed(*args, **kwargs):
        raise service.Unreachable("service_busy", "Unavailable", answered=True)

    wav, engine, error = process._make_sound(CARD, "audible", "aisense", failed, "afsk")
    assert engine == "local" and error.answered
    assert wav == method_tx.encode(CARD.encode(), "audible", "afsk")
    result = process._heard(signed("afsk"), "auto", "command", failed, NOW, "aisense", method="afsk")
    assert result["fallback"]["sent"] == "yes" and result["signature"] == "verified"
    assert result["engine"] == "local" and result["method"] == "afsk"


def test_old_service_that_ignores_method_does_not_make_us_play_fsk():
    old = codec.encode(CARD.encode())
    wav, engine, error = process._make_sound(CARD, "audible", "aisense", lambda *a, **kw: old, "chirp")
    assert engine == "local" and error.reason == "different_frame"
    assert wav == method_tx.encode(CARD.encode(), "audible", "chirp")

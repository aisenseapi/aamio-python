"""Offline checks for AI SENSE CRC32 transmission. No microphone, playback or network."""

import hashlib
import io
import json
from pathlib import Path
import sys
import wave

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "addons/earshot/src"))
from aamio_earshot import method_tx  # noqa: E402

CASES = json.loads(Path(__file__).with_name("card_vectors.json").read_text("utf-8"))["proof"]["cases"]
VALID = next(case for case in CASES if case["id"] == "valid")
CARD = VALID["card"].encode("ascii")
PROOF = VALID["proof"].encode("ascii")


# SHA-256 of the complete WAV for CARD from the independent PHP implementation,
# aisense_audio_transmit(CARD, band, method), 15 December 2026.
@pytest.mark.parametrize("band,method,expected", [
    ("audible", "chirp", "ef76d52216393fa6a058c38a0a90767938e5f1700b7295a9fdb3e1b43f4a24ae"),
    ("audible", "ook", "d93c96582a1ff10436441e40811d0246540de6c412de5d47de7cf170038cdda8"),
    ("audible", "afsk", "a99540df8a4d9ec2975dd5e92aa2373586037dad920bf54efdca6e53a2bd7e07"),
    ("high", "chirp", "8d6f19af1963667fa578bd21a0916fcbd069eddb3da0e4fdd3a80c2a99f33a33"),
    ("high", "ook", "58a9c574b23042657108caac9bd174c44a6202f46fb5ee17992041fce863fcc9"),
    ("high", "afsk", "ff48d800cb31668d156661fb3ff40dad410cd6c6c0f0102a3c6807f7543efac9"),
    ("ultrasound", "chirp", "d334bce302660d388dc7c1d8658423dff5a4a2c45e9b7b06103a20cdcd6d2e94"),
    ("ultrasound", "ook", "5d3b7b6fa908c6b3e23fff1fe0bbe6d4d1fd6bf1bed66d93214bef95fdfe3207"),
    ("ultrasound", "afsk", "1c8fed048422ce3b5a0a5517ede03ce8f901a31e911b6a7b7e5247ccd0677516"),
])
def test_wav_matches_the_php_encoder(band, method, expected):
    sound = method_tx.encode(CARD, band, method)
    assert hashlib.sha256(sound).hexdigest() == expected


def samples(sound):
    with wave.open(io.BytesIO(sound)) as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 48000)
        pcm = wav.readframes(wav.getnframes())
        assert len(pcm) == wav.getnframes() * 2
        return pcm


@pytest.mark.parametrize("method,maximum", [("chirp", 12.98), ("ook", 25.46), ("afsk", 12.98)])
def test_duration_matches_every_payload_length_including_partial_groups(method, maximum):
    data = bytes(range(128))
    for size in range(1, 129):
        pcm = samples(method_tx.encode(data[:size], "audible", method))
        assert method_tx.duration_seconds(size, method) == len(pcm) / 96000, size
    assert method_tx.duration_seconds(128, method) == maximum


@pytest.mark.parametrize("method", ["chirp", "afsk"])
@pytest.mark.parametrize("band,above", [("audible", "high"), ("high", "ultrasound")])
def test_proof_follows_card_with_a_full_second_between_the_padded_frames(method, band, above):
    pair = samples(method_tx.encode_after(CARD, PROOF, band, method))
    assert len(pair) / 96000 == 22.8
    first = samples(method_tx.encode(CARD, band, method))
    second = samples(method_tx.encode(PROOF, above, method))
    assert pair == first + bytes(96000) + second


def test_ook_pair_must_fit_the_recording_window_including_the_gap():
    part = bytes(94)
    assert len(samples(method_tx.encode_after(part, part, "audible", "ook", 1.24))) == 40 * 96000
    with pytest.raises(ValueError, match="40 seconds"):
        method_tx.encode_after(part, part, "audible", "ook", 1.24 + 1 / 48000)
    with pytest.raises(ValueError, match="40 seconds"):
        method_tx.encode_after(CARD, PROOF, "audible", "ook")


@pytest.mark.parametrize("payload", [b"", bytes(129), "text"])
def test_payload_must_be_one_to_128_bytes_in_each_frame(payload):
    with pytest.raises(ValueError):
        method_tx.encode(payload, "audible", "afsk")
    with pytest.raises(ValueError):
        method_tx.encode_after(CARD, payload, "audible", "chirp")
    with pytest.raises(ValueError):
        method_tx.encode_after(payload, PROOF, "high", "chirp")


@pytest.mark.parametrize("gap", [-0.1, 41, float("nan"), float("inf"), True])
def test_invalid_gap_is_refused(gap):
    with pytest.raises(ValueError):
        method_tx.encode_after(CARD, PROOF, "audible", "afsk", gap)


def test_unknown_band_and_method_never_default_to_another_signal():
    with pytest.raises(ValueError):
        method_tx.encode(CARD, "auto", "chirp")
    with pytest.raises(ValueError):
        method_tx.encode(CARD, "audible", "morse")
    with pytest.raises(ValueError):
        method_tx.encode_after(CARD, PROOF, "ultrasound", "afsk")

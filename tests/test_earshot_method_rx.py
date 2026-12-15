"""Synthetic WAV and streaming checks for the local CRC32 receiver."""

import array
import base64
from pathlib import Path
import random
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "addons/earshot/src"))
from aamio_earshot import codec, method_rx, method_tx  # noqa: E402

METHODS = ("chirp", "ook", "afsk")


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("band", codec.MODES)
def test_offset_quiet_binary_at_44100_in_the_second_channel(method, band):
    data = b"\x00\xffHEI"
    sound = method_tx.encode(data, band, method)
    samples = codec.parse_wav(sound)["samples"]
    noise = random.Random(801)
    stereo = array.array("h", [0]) * (1793 * 2)
    for i in range(len(samples) * 44100 // 48000 - 1):
        pos = i * 48000 / 44100
        left = int(pos)
        value = samples[left] + (samples[left + 1] - samples[left]) * (pos - left)
        stereo.extend((0, int(value * .35 + noise.randint(-130, 130))))
    if sys.byteorder != "little":
        stereo.byteswap()
    result = method_rx.decode(codec.wav(stereo.tobytes(), 44100, 2), "auto", method)
    assert result["mode"] == band and result["method"] == method
    assert result["integrity"] == "crc32" and result["corrected_bits"] == 0
    assert base64.b64decode(result["data_base64"]) == data
    assert result["text"] is None and result["byte_length"] == len(data)
    assert result["start"] == pytest.approx(.25 + 1793 / 44100, abs=.003)
    assert result["end"] == pytest.approx(result["duration_seconds"] - .25, abs=.003)


@pytest.mark.parametrize("method", METHODS)
def test_wrong_band_broken_crc_and_truncated_pilot_fail_closed(method):
    sound = method_tx.encode(b"abcdefgh", "audible", method)
    changed = method_tx.encode(b"Abcdefgh", "audible", method)
    # Keep the original checksum but replace the complete first payload symbol.
    cut = int(len(sound) * .59) // 2 * 2
    assert sound[:cut] != changed[:cut] and sound[cut:] != changed[cut:]
    assert method_rx.decode(changed[:cut] + sound[cut:], "audible", method) is None
    assert method_rx.decode(codec.wav(sound[44:-32000]), "audible", method) is None
    assert method_rx.decode(sound, "high", method) is None


@pytest.mark.parametrize("method", METHODS)
def test_back_to_back_frames_in_irregular_chunks_are_returned_once(method):
    payloads = [b"!", bytes(range(128))]
    pcm = b"".join(method_tx.encode(data, "high", method)[44:] for data in payloads)
    reader = method_rx.Reader("high", 48000, method)
    samples = codec.parse_wav(codec.wav(pcm))["samples"]
    packets = []
    for i in range(0, len(samples), 2957):
        reader.feed(samples[i:i + 2957])
        packets.extend(reader.packets())
    assert [p["data"] for p in packets] == payloads
    assert packets[0]["end"] < packets[1]["start"]
    assert reader.packets() == []


@pytest.mark.parametrize("method", METHODS)
def test_forty_seconds_of_silence_keep_at_most_a_group_and_sync(method):
    reader = method_rx.Reader("audible", 44100, method)
    quiet = array.array("h", [0]) * 4410
    for _ in range(400):
        reader.feed(quiet)
        assert reader.packets() == []
        assert len(reader.trace) <= 2 * reader.ticks
        assert len(reader.baseband.zr) <= 40


@pytest.mark.parametrize("method", ["fsk", "morse", "dtmf", [], None])
def test_other_methods_are_rejected_before_reading_audio(method):
    with pytest.raises(ValueError, match="Choose chirp"):
        method_rx.decode(b"", "auto", method)

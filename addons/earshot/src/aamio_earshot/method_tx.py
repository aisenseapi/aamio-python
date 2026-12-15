"""Local AI SENSE framed audio encoders. CRC32 covers method, band, size and payload."""

from functools import lru_cache
import math
import struct
import zlib

from . import codec


MAGIC = {"chirp": b"C", "ook": b"K", "afsk": b"F"}
BAND = {"audible": b"1", "high": b"2", "ultrasound": b"3"}
SWEEP_HZ = {"audible": 2000, "high": 15100, "ultrasound": 19100}
KEY_HZ = {"audible": 600, "high": 13600, "ultrasound": 20400}
OFFSET_HZ = {"audible": 0, "high": 13200, "ultrasound": 17200}
GROUP = 8
PAD = bytes(codec.SAMPLE_RATE // 4 * 2)


def _frame_samples(size, method):
    if type(size) is not int or not 1 <= size <= codec.MAX_BYTES:
        raise ValueError("Each frame carries 1 to 128 bytes.")
    if not isinstance(method, str) or method not in MAGIC:
        raise ValueError("Use chirp, ook or afsk for a CRC32 frame.")
    # Four byte times of sync, three header bytes, four CRC bytes, one pilot per group.
    count = size + 7
    pilots = (count + GROUP - 1) // GROUP
    per_byte = 7680 if method == "ook" else 3840
    return codec.SAMPLE_RATE // 2 + (4 + count + pilots) * per_byte


def duration_seconds(size, method):
    """Duration including the two quarter-second pads for a payload of size bytes."""
    return _frame_samples(size, method) / codec.SAMPLE_RATE


def _tone(hz, shift=None):
    """10 ms keyed carrier or 40 ms cyclic chirp, with the same taper as the API."""
    count = 480 if shift is None else 1920
    samples = []
    for j in range(count):
        if shift is None:
            phase = hz * (math.tau * j / codec.SAMPLE_RATE)
        else:
            t = ((j + shift * 120) % count) / codec.SAMPLE_RATE
            sweep = (20000 * t - 800) * t
            phase = math.tau * (hz * t + (-sweep if shift == 16 else sweep))
        fade = min(j, count - 1 - j, 47)
        envelope = math.sin(math.pi / 2 * fade / 47) ** 2
        samples.append(codec.php_round(9830 * math.cos(phase) * envelope))
    return struct.pack("<%dh" % count, *samples)


@lru_cache(maxsize=9)
def _alphabet(mode, method):
    """Only fixed waveforms are shared. Never cache a frame or user data."""
    if method == "chirp":
        tones = tuple(_tone(SWEEP_HZ[mode], i) for i in range(17))
        return tones, (0, 0, 0, 0, 16, 16, 3, 12), (16, 9), 4
    if method == "ook":
        on = _tone(KEY_HZ[mode])
        silence = bytes(len(on))
        tones = (silence + on, on + silence)
    else:
        offset = OFFSET_HZ[mode]
        tones = (_tone(2200 + offset), _tone(1200 + offset))
    return tones, tuple(map(int, "10101010101010101101001110010001")), tuple(map(int, "11010010")), 1


def _pcm(data, mode, method):
    if not isinstance(mode, str) or mode not in BAND:
        raise ValueError("Mode must be audible, high or ultrasound.")
    body = MAGIC[method] + BAND[mode] + bytes([len(data)]) + data
    packet = body + struct.pack(">I", zlib.crc32(body))
    tones, preamble, pilot, width = _alphabet(mode, method)
    symbols = list(preamble)
    for start in range(0, len(packet), GROUP):
        for byte in packet[start:start + GROUP]:
            symbols.extend((byte >> bit) & ((1 << width) - 1) for bit in range(8 - width, -1, -width))
        symbols.extend(pilot)
    return PAD + b"".join(tones[i] for i in symbols) + PAD


def encode(data, mode, method):
    """One mono PCM16 WAV at 48 kHz."""
    if not isinstance(data, bytes):
        raise ValueError("The frame payload must be bytes.")
    _frame_samples(len(data), method)
    return codec.wav(_pcm(data, mode, method))


def encode_after(first, second, mode, method, gap_seconds=1.0):
    """Put the proof in the next band, rejecting an overlong pair before creating sound."""
    above = codec.band_after(mode)
    if above is None:
        raise ValueError("A signed card needs audible or high so the proof has a band above it.")
    if not isinstance(first, bytes) or not isinstance(second, bytes):
        raise ValueError("Both frame payloads must be bytes.")
    if type(gap_seconds) not in (int, float) or not 0 <= gap_seconds <= codec.MAX_SECONDS:
        raise ValueError("The gap must be within 0 to 40 seconds.")
    gap = int(gap_seconds * codec.SAMPLE_RATE)
    samples = _frame_samples(len(first), method) + gap + _frame_samples(len(second), method)
    if samples > codec.MAX_SECONDS * codec.SAMPLE_RATE:
        raise ValueError("The card and proof exceed 40 seconds together. Choose a shorter card or a faster method.")
    return codec.wav(_pcm(first, mode, method) + bytes(2 * gap) + _pcm(second, above, method))

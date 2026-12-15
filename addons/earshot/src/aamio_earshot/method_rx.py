"""Local receiver for the three CRC-framed AI SENSE audio methods.

The method is explicit. Auto detection searches only its frequency bands.
A valid checksum covers the method, band, length and exact payload bytes.
"""

import base64
import math
import zlib

from . import codec, method_tx, stream


_HEADER = "10101010101010101101001110010001"
_PILOT = "11010010"


def _centre(method, mode):
    if method == "afsk":
        return 1700 + method_tx.OFFSET_HZ[mode]
    if method == "ook":
        return method_tx.KEY_HZ[mode]
    return method_tx.SWEEP_HZ[mode]


def _chirp_trace(real, imag, rate, first=0, base=0):
    """Direction of the instantaneous frequency on a half-millisecond grid."""
    trace = []
    for tick in range(first, first + len(real)):
        k = 1 + codec.php_round(tick * rate / 2000) - base
        if k >= len(real):
            break
        a, b, c, d = real[k], imag[k], real[k - 1], imag[k - 1]
        trace.append(2 * (b * c - a * d) / (a * a + b * b + c * c + d * d + 1e8))
    return trace


def _key_trace(real, imag, rate, afsk, first=0, base=0):
    """Measure the central 8 ms of each 10 ms tone, sliding by 1 ms.

    The two AFSK tones are 500 Hz below and above the mixer. For OOK we
    measure just the centre. Use absolute time, including for 44.1 kHz input.
    """
    length = codec.php_round(rate * .008)
    twiddle = [complex(math.cos(2 * math.pi * 500 * j / rate),
                       math.sin(2 * math.pi * 500 * j / rate)) for j in range(length)]
    trace = []
    for tick in range(first + 1, first + len(real) + 1):
        k = codec.php_round(tick * rate / 1000) - base
        if k + length > len(real):
            break
        if afsk:
            low = high = 0j
            for j, weight in enumerate(twiddle):
                sample = complex(real[k + j], imag[k + j])
                low += sample * weight
                high += sample * weight.conjugate()
            trace.append(abs(low) - abs(high))
        else:
            trace.append(math.hypot(sum(real[k:k + length]), sum(imag[k:k + length])))
    return trace


def _pattern(method, pilot=False, step=1):
    """Sample offsets and expected values for a preamble or block pilot."""
    weights = []
    if method == "chirp":
        symbols = (16, 9) if pilot else (0, 0, 0, 0, 16, 16, 3, 12)
        for j, symbol in enumerate(symbols):
            sign = -1 if symbol == 16 else 1
            for k in range(step // 2, 80, step):
                phase = ((k + 5 * symbol) % 80 + .5) / 80
                weights.append((j * 80 + k, sign * math.sin(math.pi * (phase - .5))))
    else:
        span = 20 if method == "ook" else 10
        for j, bit in enumerate(_PILOT if pilot else _HEADER):
            value = 1 if bit == "1" else -1
            weights.append((j * span, value))
            if method == "ook":
                weights.append((j * span + 10, -value))
    return weights


def _locate(trace, weights, lo, hi, step=1):
    """Position with the greatest positive normalized correlation above 0.54."""
    threshold = .54 ** 2 * sum(w * w for _, w in weights)
    best = None
    stop = min(hi + 1, len(trace) - weights[-1][0])
    for p in range(max(lo, 0), stop, step):
        dot = power = 0.0
        for offset, weight in weights:
            value = trace[p + offset]
            dot += value * weight
            power += value * value
        if dot > 0 and dot * dot > threshold * power:
            threshold = dot * dot / power
            best = p
    return best


# Each symbol is one of 16 cyclic shifts of an upward sweep.
_RAMP = tuple(math.sin(math.pi * ((j + .5) / 16 - .5)) for j in range(16))
_SHIFTS = tuple(_RAMP[n:] + _RAMP[:n] for n in range(16))


def _chirp_symbol(trace, pos, scale):
    bins = [sum(trace[codec.php_round(pos + k * scale)] for k in range(j, j + 5))
            for j in range(0, 80, 5)]
    return max(range(16), key=lambda n: sum(a * b for a, b in zip(bins, _SHIFTS[n])))


class _Frame:
    """A preamble under consideration. Read at most one group between pilots."""

    def __init__(self, start, reader):
        self.start = start
        self.cursor = start + reader.header
        self.packet = bytearray()
        self.expected = method_tx.GROUP

    def read(self, reader):
        """True for a complete, valid frame, False on failure, None while waiting."""
        trace = reader.trace
        while len(self.packet) < self.expected:
            count = min(method_tx.GROUP, self.expected - len(self.packet))
            duration = count * reader.per_byte
            cursor = self.cursor - reader.base
            predicted = cursor + duration
            if predicted + reader.margin + reader.pilot > len(trace) + reader.tail:
                return None
            end = _locate(trace, reader.marker, predicted - reader.margin, predicted + reader.margin)
            if end is None:
                return False
            # Adjust to each measured block interval, including the last partial block.
            scale = (end - cursor) / duration
            offset = 0
            for _ in range(count):
                byte = 0
                for _ in range(0, 8, reader.width):
                    pos = cursor + offset * scale
                    if reader.method == "chirp":
                        value = _chirp_symbol(trace, pos, scale)
                    else:
                        other = trace[codec.php_round(pos + 10 * scale)] if reader.method == "ook" else 0
                        value = int(trace[codec.php_round(pos)] > other)
                    byte = (byte << reader.width) | value
                    offset += reader.span
                self.packet.append(byte)
            if len(self.packet) == method_tx.GROUP:
                if self.packet[:2] != reader.tag or not 1 <= self.packet[2] <= codec.MAX_BYTES:
                    return False
                self.expected = self.packet[2] + 7
            self.cursor = reader.base + end + reader.pilot
        return zlib.crc32(self.packet[:-4]) == int.from_bytes(self.packet[-4:], "big")


class Reader:
    """One band, fed arbitrary PCM16 blocks. Only a valid CRC produces a packet.

    All clocks are absolute. Retain the unscanned preamble and the unfinished
    group of each candidate, never a full recording. The baseband decimator is
    the same one as in the FSK stream.
    """

    def __init__(self, mode, rate, method):
        if not isinstance(method, str) or method not in method_tx.MAGIC or mode not in codec.MODES:
            raise ValueError("Choose chirp, ook or afsk, and audible, high or ultrasound.")
        if rate not in (44100, 48000):
            raise ValueError("Choose 44100 or 48000 Hz.")
        chirp = method == "chirp"
        self.mode, self.method = mode, method
        self.tag = method_tx.MAGIC[method] + method_tx.BAND[mode]
        self.baseband = stream.Baseband(rate, _centre(method, mode))
        self.ticks = 2000 if chirp else 1000
        self.width = 4 if chirp else 1
        self.span = 80 if chirp else (20 if method == "ook" else 10)
        self.header = self.span * (8 if chirp else len(_HEADER))
        self.pilot = self.span * (2 if chirp else len(_PILOT))
        self.per_byte = 8 // self.width * self.span
        self.margin = 10 if chirp else 5
        # An 8 ms window offset by 1 ms ends 9 ms after its trace index.
        self.tail = 0 if chirp else 9
        self.sync = _pattern(method)
        self.rough = _pattern(method, step=10) if chirp else self.sync
        self.marker = _pattern(method, pilot=True)
        self.base = self.scanned = self.consumed = 0
        self.trace = []
        self.pending = []

    def feed(self, samples):
        self.baseband.feed(samples)

    def _extend(self):
        bb = self.baseband
        first = self.base + len(self.trace)
        if self.method == "chirp":
            self.trace.extend(_chirp_trace(bb.zr, bb.zi, bb.fs, first, bb.base))
        else:
            self.trace.extend(_key_trace(bb.zr, bb.zi, bb.fs, self.method == "afsk", first, bb.base))
        # Leave the preceding sample for the instantaneous frequency discriminator.
        keep = codec.php_round((self.base + len(self.trace)) * bb.fs / self.ticks)
        bb.drop_before(min(bb.end(), keep))

    def _scan(self):
        # Fixed windows make the candidates independent of input block size.
        # Refine across either edge of each window and coalesce duplicate starts.
        step = self.ticks // 10
        limit = len(self.trace) + self.base - self.header - 8
        while self.scanned + step <= limit:
            lo = self.scanned - self.base
            self.scanned += step
            rough = _locate(self.trace, self.rough, lo, lo + step - 1, 2)
            if rough is None:
                continue
            local = _locate(self.trace, self.sync, rough - 8, rough + 8)
            if local is None:
                continue
            start = self.base + local
            if start >= self.consumed and not any(abs(start - f.start) <= 8 for f in self.pending):
                self.pending.append(_Frame(start, self))

    def packets(self):
        """Return newly completed frames, with start and end measured in seconds."""
        self._extend()
        self._scan()
        results = []
        waiting = []
        for frame in self.pending:
            if frame.start < self.consumed:
                continue
            valid = frame.read(self)
            if valid is None:
                waiting.append(frame)
            elif valid:
                results.append({"data": bytes(frame.packet[3:-4]), "corrected_bits": 0,
                                "start": frame.start / self.ticks, "end": frame.cursor / self.ticks})
                self.consumed = frame.cursor
        self.pending = [f for f in waiting if f.start >= self.consumed]
        keep = min([self.scanned - 8] + [f.cursor for f in self.pending])
        if keep > self.base:
            del self.trace[:keep - self.base]
            self.base = keep
        return results


def decode(sound, mode, method):
    """Return one intact frame or None. Start and end are in seconds without padding."""
    if not isinstance(method, str) or method not in method_tx.MAGIC or mode not in ("auto",) + codec.MODES:
        raise ValueError("Choose chirp, ook or afsk, and auto, audible, high or ultrasound.")
    if not isinstance(sound, (bytes, bytearray)):
        raise ValueError("Use a PCM16 WAV recording.")
    recording = codec.parse_wav(sound)
    samples, rate = recording["samples"], recording["sample_rate"]
    for band in codec.MODES if mode == "auto" else (mode,):
        reader = Reader(band, rate, method)
        for i in range(0, len(samples), rate):
            reader.feed(samples[i:i + rate])
            packets = reader.packets()
            if packets:
                break
        if not packets:
            continue
        packet = packets[0]
        data = packet["data"]
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        return {"data_base64": base64.b64encode(data).decode("ascii"), "byte_length": len(data),
                "text": text, "protocol": "aisense-audio-" + method + "-v1", "method": method,
                "mode": band, "integrity": "crc32", "corrected_bits": 0, "sample_rate": rate,
                "duration_seconds": recording["duration_seconds"], "start": packet["start"], "end": packet["end"]}
    return None

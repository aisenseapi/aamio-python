"""Hop frames for sound in one room: one of 16 tones per symbol, in three sets in turn. Audio only. Integrity and peer
authentication belong to Aamio."""
from array import array
from functools import lru_cache
import math
import sys
from . import hop_frame as frame, codec

LEAD_SECONDS = 0.5
MAX_BYTES = 255
RATE = 48000
SYNC = (10, 4, 12, 1, 2, 3, 11, 1, 6, 1, 2, 13)
FREQ = tuple(base+50*i for base in (1100,4100) for i in range(24))
dot = getattr(math, "sumprod", lambda a,b: sum(x*y for x,y in zip(a,b)))


def duration_seconds(n):
    return 2*LEAD_SECONDS + (len(SYNC)+15*(1+frame.count(n)))/20


@lru_cache(maxsize=48)
def _tone(idx):
    samples = array("h", (int(14000*min(1, i/240, (2399-i)/240)*math.sin(math.tau*FREQ[idx]*i/RATE))
                          for i in range(2400)))
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()


def encode(payload, mode="audible"):
    if mode != "audible":
        raise ValueError("hop requires the audible band")
    symbols = list(SYNC) + frame.encode(bytes(payload))
    pause = bytes(RATE)
    pcm = b"".join(_tone(3*v + i%3) for i, v in enumerate(symbols))
    return codec.wav(pause + pcm + pause)


@lru_cache(maxsize=4)
def _tables(rate):
    # 40 ms gives integer cycles and orthogonal bins at 50 Hz spacing.
    n = round(0.040*rate/3)
    def pair(freq):
        angle = math.tau*freq*3/rate
        return tuple([fn(angle*i) for i in range(n)] for fn in (math.cos, math.sin))
    return tuple(pair(f) for f in FREQ), n


class Reader:
    """Bounded streaming receiver. Emits only complete, verified frames of raw bytes."""

    def __init__(self, mode="audible", rate=RATE):
        if mode not in ("audible", "auto") or rate not in (44100, 48000):
            raise ValueError("hop needs audible 44100 or 48000 Hz mono PCM")
        self.rate = rate
        self.step = rate//20
        self.tables, self.length = _tables(rate)
        self.buffer = array("h")
        self.offset = self.cursor = 0
        self.done = []
        self.start = None
        self.symbols = []
        self.total = 0
        self.rms = 0.0

    def level(self):
        return self.rms

    def busy(self):
        return self.start is not None

    def feed(self, samples):
        if isinstance(samples, (bytes, bytearray)):
            data = array("h")
            data.frombytes(samples)
            if sys.byteorder != "little":
                data.byteswap()
            samples = data
        if not len(samples):
            return
        part = samples[-self.step::12]
        self.rms = math.sqrt(sum(v*v for v in part)/len(part))/32768
        for i in range(0, len(samples), self.rate):
            self.buffer.extend(samples[i:i+self.rate])
            self._advance()

    def packets(self):
        out, self.done = self.done, []
        return out

    def _window(self, x):
        i = round(x+self.step*0.10)
        return [float(v) for v in self.buffer[i:i+3*self.length:3]]

    def _power(self, z, i):
        a,b = self.tables[i]
        return dot(z,a)**2 + dot(z,b)**2

    def _match(self, x):
        # Discard noise and other preambles before testing all sixteen tones.
        score = 0
        for i, symbol in enumerate(SYNC):
            z = self._window(x + self.step*i)
            energy = dot(z,z)
            if energy < 4*len(z):
                return 0
            part = self._power(z, 3*symbol+i%3) / (len(z)*energy)
            if part < 0.032:
                return 0
            score += part
        return score

    def _reset(self):
        self.start = None
        self.symbols = []
        self.total = 0

    def _advance(self):
        step = self.step
        while True:
            if self.start is None:
                if self.cursor+(len(SYNC)+1)*step > len(self.buffer):
                    break
                if not self._match(self.cursor):
                    self.cursor += step//6
                    continue
                starts = range(self.cursor, self.cursor+step, max(1,step//24))
                best = max(starts, key=self._match)
                self.start = self.offset+best
                self.cursor = best + len(SYNC)*step
            if self.cursor+step+step//10 > len(self.buffer):
                break
            z = self._window(self.cursor)
            bank = len(self.symbols)%3
            powers = [self._power(z, bank+3*i) for i in range(16)]
            top = max(range(16), key=powers.__getitem__)
            self.symbols.append(top)
            # Follow slow clock error with the early/late energy of the winning tone.
            idx = 3*top+bank
            early = self._power(self._window(self.cursor-step*0.08),idx)
            late = self._power(self._window(self.cursor+step*0.08),idx)
            adjust = max(-0.02,min(0.02,0.10*(late-early)/max(1,powers[top])))
            self.cursor += step + round(adjust*step)
            if len(self.symbols)==15:
                try:
                    n, _ = frame.header(self.symbols)
                except ValueError:
                    self._reset()
                    continue
                self.total = 15*(1+frame.count(n))
            if len(self.symbols)==self.total:
                try:
                    payload, errors = frame.decode(self.symbols)
                except ValueError:
                    pass
                else:
                    self.done.append(dict(data=payload, corrected_bits=errors, start=self.start/self.rate,
                                          end=(self.offset+self.cursor)/self.rate))
                self._reset()
        discard = max(0,self.cursor-step)
        if discard:
            del self.buffer[:discard]
            self.cursor -= discard
            self.offset += discard

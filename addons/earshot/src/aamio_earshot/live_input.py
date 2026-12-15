"""One bounded local microphone stream for a listen call."""

import array
import queue
import time

from . import audio

BLOCKS_PER_SECOND = 10
BACKLOG = 2 * BLOCKS_PER_SECOND
GRACE = 2.0


class _Input:
    """The device lends its buffer only until the callback returns. Decode on the caller's thread."""

    def __init__(self, device, rate, seconds):
        self.stop = device.CallbackStop
        self.size = rate // BLOCKS_PER_SECOND
        self.left = seconds * BLOCKS_PER_SECOND
        self.blocks = queue.Queue(maxsize=BACKLOG)
        self.failure = None

    def heard(self, data, frames, when, status):
        if status or frames != self.size or len(data) != self.size * 2:
            self.failure = "The microphone lost samples. Check the input device and listen again."
        try:
            self.blocks.put_nowait(b"" if self.failure else bytes(data))
        except queue.Full:
            self.failure = "The listener fell behind the microphone. Reduce the load and listen again."
        self.left -= 1
        if self.failure or self.left == 0:
            raise self.stop

    def check(self, deadline):
        if self.failure:
            raise audio.Unavailable("recorder_overflow", self.failure)
        if time.monotonic() >= deadline:
            raise audio.Unavailable("recorder_timeout", "Live listening ran out of time. Check the microphone and system load.")

    def read(self, deadline):
        self.check(deadline)
        try:
            raw = self.blocks.get(timeout=max(0.0, min(GRACE, deadline - time.monotonic())))
        except queue.Empty:
            raise audio.Unavailable("recorder_timeout", "The microphone stopped sending sound. Check it and listen again.") from None
        self.check(deadline)
        return array.array("h", raw)


def capture(seconds, on_chunk, device=None, *, max_seconds=40):
    """Feed (sample rate, native int16 samples) until on_chunk says stop. Return seconds fed."""
    if type(seconds) is not int or max_seconds not in (40, 60) or not 1 <= seconds <= max_seconds:
        raise ValueError("live listening needs 1 to %d whole seconds" % max_seconds)
    device = audio._sounddevice() if device is None else device
    if device is None:
        raise audio.Unavailable("no_recorder", "Live listening needs sounddevice and PortAudio on this machine.")
    deadline = time.monotonic() + seconds + GRACE
    for rate in audio.RATES:
        source = _Input(device, rate, seconds)
        source.check(deadline)
        stream = None
        try:
            try:
                stream = device.RawInputStream(samplerate=rate, channels=1, dtype="int16",
                                               blocksize=source.size, callback=source.heard)
                stream.start()
            except Exception as error:
                failure = str(error)
                continue
            fed = 0
            while fed < rate * seconds:
                samples = source.read(deadline)
                done = on_chunk(rate, samples)
                fed += len(samples)
                source.check(deadline)
                if done:
                    break
            return fed / rate
        finally:
            if stream is not None:
                # PortAudio drops pending buffers when a running input stream is closed.
                try:
                    stream.close()
                except Exception as error:
                    raise audio.Unavailable("recorder_failed", "Could not close the microphone. Check the input device.") from error
    raise audio.Unavailable("recorder_failed", "Could not start the microphone. Check permissions and input settings. " + failure)

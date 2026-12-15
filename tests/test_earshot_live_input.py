"""Local capture with a fake PortAudio device. These tests never open a microphone."""

import array
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "addons", "earshot", "src"))
from aamio_earshot import audio, live_input  # noqa: E402


class Device:
    class CallbackStop(Exception):
        pass

    def __init__(self, give, fail_first=False):
        self.give = give
        self.fail_first = fail_first
        self.opened = []
        self.closed = []
        self.stops = []

    def RawInputStream(self, samplerate, channels, dtype, blocksize, callback):
        assert channels == 1 and dtype == "int16" and blocksize == samplerate // 10
        self.opened.append(samplerate)
        device = self

        class Stream:
            def start(self):
                if device.fail_first and len(device.opened) == 1:
                    raise OSError("rate unavailable")
                try:
                    device.give(callback, blocksize)
                except device.CallbackStop:
                    device.stops.append(samplerate)

            def close(self):
                device.closed.append(samplerate)

        return Stream()


def give(callback, size):
    # Reuse and change the device buffer after every call.
    data = bytearray(size * 2)
    for n in range(12):
        data[:] = array.array("h", [-n, n] * (size // 2)).tobytes()
        callback(data, size, None, False)


@pytest.mark.parametrize("first", [True, False])
def test_duration_is_a_sample_limit_at_both_rates(monkeypatch, first):
    device = Device(give, fail_first=not first)
    monkeypatch.setattr(audio, "_sounddevice", lambda: device)
    blocks = []
    duration = live_input.capture(1, lambda rate, data: blocks.append((rate, data)))
    expected = 48000 if first else 44100
    assert duration == 1.0 and len(blocks) == 10
    for n, (rate, samples) in enumerate(blocks):
        assert isinstance(samples, array.array) and samples.typecode == "h"
        assert rate == expected and len(samples) == expected // 10
        assert samples.tolist()[:2] == [-n, n]
    assert device.opened == device.closed == ([48000] if first else [48000, 44100])
    assert device.stops == [expected]


def test_stop_immediately_and_return_only_decoded_time():
    received = []
    device = Device(give)

    def accept(rate, data):
        received.append(data[1])
        return len(received) == 3

    assert live_input.capture(40, accept, device) == 0.3
    assert received == [0, 1, 2]
    assert device.opened == device.closed == [48000]


def test_callback_failure_releases_the_device_and_never_switches_rate():
    device = Device(give)

    def fail(rate, data):
        raise RuntimeError("decoder failure")

    with pytest.raises(RuntimeError, match="decoder failure"):
        live_input.capture(40, fail, device)
    assert device.opened == device.closed == [48000]


def test_device_overrun_during_decode_takes_precedence_over_early_result():
    # A PortAudio-like background callback reports a gap while the caller is still decoding.
    running, finished = threading.Event(), threading.Event()
    threads = []

    def start(callback, size):
        def deliver():
            callback(bytes(2 * size), size, None, False)
            if running.wait(2):
                try:
                    callback(bytes(2 * size), size, None, True)
                except Device.CallbackStop:
                    finished.set()

        threads.append(threading.Thread(target=deliver))
        threads[0].start()

    def process(rate, data):
        assert threading.current_thread() is not threads[0]
        running.set()
        assert finished.wait(2)
        return True

    device = Device(start)
    with pytest.raises(audio.Unavailable) as error:
        live_input.capture(40, process, device)
    threads[0].join(2)
    assert not threads[0].is_alive()
    assert error.value.reason == "recorder_overflow"
    assert device.opened == device.closed == [48000]


@pytest.mark.parametrize("fault", ["overrun", "short", "wrong_frames", "backlog"])
def test_no_read_across_lost_sound(fault):
    def broken(callback, size):
        data = bytes(2 * size)
        if fault == "backlog":
            for _ in range(live_input.BACKLOG + 1):
                callback(data, size, None, False)
        else:
            callback(data[:-2] if fault == "short" else data, size - (fault == "wrong_frames"), None, fault == "overrun")

    device = Device(broken)
    with pytest.raises(audio.Unavailable) as error:
        live_input.capture(40, lambda *_: pytest.fail("lost sound was accepted"), device)
    assert error.value.reason == "recorder_overflow"
    assert device.opened == device.closed == device.stops == [48000]


def test_stalled_input_does_not_wait_forever_or_retry_after_first_chunk(monkeypatch):
    monkeypatch.setattr(live_input, "GRACE", 0.03)
    device = Device(lambda callback, size: callback(bytes(2 * size), size, None, False))
    seen = []
    with pytest.raises(audio.Unavailable) as error:
        live_input.capture(40, lambda rate, data: seen.append(rate), device)
    assert error.value.reason == "recorder_timeout" and seen == [48000]
    assert device.opened == device.closed == [48000]


def test_total_deadline_even_if_a_new_buffer_is_available(monkeypatch):
    clock = [10.0]
    monkeypatch.setattr(live_input, "time", type("Clock", (), {"monotonic": lambda: clock[0]}))
    device = Device(give)

    def slow(rate, data):
        clock[0] += 1 + live_input.GRACE
        return True

    with pytest.raises(audio.Unavailable) as error:
        live_input.capture(1, slow, device)
    assert error.value.reason == "recorder_timeout"
    assert device.opened == device.closed == [48000]


def test_missing_backend_and_denied_input(monkeypatch):
    monkeypatch.setattr(audio, "_sounddevice", lambda: None)
    with pytest.raises(audio.Unavailable) as error:
        live_input.capture(5, lambda *_: True)
    assert error.value.reason == "no_recorder"

    def denied(*_):
        raise OSError("access denied")

    device = Device(denied)
    with pytest.raises(audio.Unavailable) as error:
        live_input.capture(5, lambda *_: True, device)
    assert error.value.reason == "recorder_failed"
    assert device.opened == device.closed == [48000, 44100]


@pytest.mark.parametrize("seconds", [0, -1, 41, 1.5, True])
def test_duration_is_checked_before_opening_a_device(seconds):
    device = Device(give)
    with pytest.raises(ValueError):
        live_input.capture(seconds, lambda *_: True, device)
    assert not device.opened

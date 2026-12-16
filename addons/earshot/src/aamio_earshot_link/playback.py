"""Linux PCM playback through a named local program if PortAudio has no default output."""
import os
import select
import subprocess
import time

from aamio_earshot import codec, programs

PLAYERS = (
    ("pw-play", "--raw", "--rate=48000", "--channels=1", "--format=s16", "-"),
    ("paplay", "--raw", "--format=s16le", "--rate=48000", "--channels=1", "-"),
    ("aplay", "-q", "-t", "raw", "-f", "S16_LE", "-r", "48000", "-c", "1", "-"),
)
STEP = 2 * (codec.SAMPLE_RATE // 50)


def play_local(pcm, lead, stop_in_quiet):
    """Use a pipe, never a recording. One handoff only after the first tone is submitted."""
    for name, *args in PLAYERS:
        path = programs.find(name)
        if not path:
            continue
        try:
            proc = subprocess.Popen([path, *args], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, bufsize=0)
        except OSError:
            continue
        sent = 0
        try:
            pipe = proc.stdin
            os.set_blocking(pipe.fileno(), False)
            start = time.monotonic()
            deadline = start + len(pcm) / (2 * codec.SAMPLE_RATE) + 5
            while sent < len(pcm):
                if time.monotonic() >= deadline:
                    raise TimeoutError("audio player did not consume PCM in time")
                if not select.select([], [pipe], [], 0.02)[1]:
                    continue
                # Pacing the silence prevents pipe buffering from swallowing the cancel window.
                if sent <= lead:
                    remaining = start + sent / (2 * codec.SAMPLE_RATE) - time.monotonic()
                    if remaining > 0:
                        time.sleep(remaining)
                    if stop_in_quiet is not None and stop_in_quiet():
                        return False
                end = min(sent + STEP, lead if sent < lead else len(pcm))
                try:
                    written = os.write(pipe.fileno(), pcm[sent:end])
                except BlockingIOError:
                    continue
                if not written:
                    raise OSError("audio player stopped reading")
                sent += written
            pipe.close()
            if proc.wait(timeout=max(0, deadline - time.monotonic())) != 0:
                raise OSError("%s failed after PCM handoff" % name)
            return True
        except (OSError, subprocess.TimeoutExpired) as error:
            if sent > lead:
                raise OSError("%s failed after possible playback. No automatic replay." % name) from error
            # The player failed before a single tone. The next backend can safely try.
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.stdin.close()
            proc.wait()
    raise OSError("no working default speaker. Check PortAudio, pw-play, paplay or aplay")

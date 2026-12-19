"""Operator-started Ollama instances and optional, read-only NVIDIA load samples."""
import os
import shutil
import subprocess
import sys
import threading
import time

from .config import DEVICE


def _query(fields):
    executable = (os.path.join(os.environ["SystemRoot"], "System32", "nvidia-smi.exe")
                  if os.name == "nt" else "nvidia-smi")
    return subprocess.check_output([executable, "--query-gpu=" + fields, "--format=csv,noheader,nounits"],
                                   text=True, stderr=subprocess.DEVNULL, timeout=2,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).splitlines()


def devices():
    result = {}
    for line in _query("index,uuid"):
        index, uid = map(str.strip, line.split(","))
        if index.isdecimal() and uid.startswith("GPU-") and DEVICE.fullmatch(uid):
            result["gpu:" + index] = uid
            result[uid.lower()] = uid
    return result


def environment(instance, base):
    """A private child environment. Leave the shell and existing Ollama servers alone."""
    env = dict(base, OLLAMA_HOST="127.0.0.1:%d" % instance.port, OLLAMA_NUM_PARALLEL=str(instance.max_parallel),
               OLLAMA_NO_CLOUD="1", OLLAMA_NOPRUNE="1")
    if instance.device == "auto":
        return env
    if instance.device == "cpu":
        env.update(CUDA_VISIBLE_DEVICES="-1", HIP_VISIBLE_DEVICES="-1", ROCR_VISIBLE_DEVICES="-1",
                   GGML_VK_VISIBLE_DEVICES="-1", OLLAMA_VULKAN="0")
    else:
        uid = devices().get(instance.device.lower())
        if not uid:
            raise ValueError("Configured NVIDIA device not found")
        env.update(CUDA_VISIBLE_DEVICES=uid, OLLAMA_VULKAN="0")
    return env


def serve(config, name):
    instance = next((i for i in config.instances if i.name == name), None)
    if instance is None:
        print("Unknown instance name", file=sys.stderr)
        return 2
    binary = shutil.which("ollama")
    if not binary:
        print("Ollama executable not found in PATH", file=sys.stderr)
        return 2
    try:
        env = environment(instance, os.environ)
        return subprocess.call([binary, "serve"], env=env)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print("Cannot start this instance (%s)" % type(error).__name__, file=sys.stderr)
        return 2


def gpu_samples():
    rows = {}
    for line in _query("index,uuid,utilization.gpu,memory.free,temperature.gpu"):
        try:
            index, uid, busy, free, temp = map(str.strip, line.split(","))
            sample = (int(busy), int(free), int(temp))
        except ValueError:
            continue
        rows["gpu:" + index] = rows[uid.lower()] = sample
    return rows


class Load:
    """Cache short-lived samples. No blocking subprocess or persistent poll loop on the request path."""

    def __init__(self):
        self.lock = threading.Lock()
        self.data = {}
        self.updated = self.next = 0
        self.running = False

    def refresh(self):
        try:
            data = gpu_samples()
            with self.lock:
                self.data, self.updated = data, time.monotonic()
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        finally:
            with self.lock:
                self.running = False

    def current(self):
        now = time.monotonic()
        with self.lock:
            if now >= self.next and not self.running:
                self.next, self.running = now + 1, True
                try:
                    threading.Thread(target=self.refresh, name="ollama-gpu-sample", daemon=True).start()
                except RuntimeError:
                    self.running = False
            return self.data.copy() if now - self.updated < 4 else {}


def pressure(sample):
    """Soft priority only. Full cards can still take requests when the alternative is full."""
    busy, free_mib, temp = sample
    if temp >= 82 or free_mib < 768:
        return 3
    if busy >= 85 or free_mib < 1536:
        return 2
    if busy >= 60 or free_mib < 2048:
        return 1
    return 0

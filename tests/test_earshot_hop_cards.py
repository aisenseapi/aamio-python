"""Offline hop card checks using public card_vectors.json examples and synthetic PCM."""
from array import array
import base64
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from nacl.signing import SigningKey

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "addons/earshot/src"))
from aamio_earshot import audio, card, codec, hop, live_input, process, service


ADDRESS = "k7rq2m4xw5tbz3yd6ena"
KEY = "11qYAYKxCrfVS_7TyWQHOg7hcvPapiMlrwIaaPcHURo"
CARD = "aamio:scope/" + ADDRESS + "?n=field&t=2000000000&v=lan&k=" + KEY
PROOF = "aamio:card-proof/1/V5TYDJHxCu60vpYzh4lWu0i_SzbBSe3o7pE2CHS5Rfnd7JJhKquFixJy4D9vYhVL2mErcNZiHYS4iuOvfrygBQ"
WRONG = "aamio:card-proof/1/_E43cRFsqeXoeZwjzU4k7aDmkXYVdFT6kHa-okdudXXOF3_CkafmkDvUY6uGTx0ChPJiO9oUmG8hQ9bqfW_qBQ"
NOW = 1800000000


def blocked(*args, **kwargs):
    pytest.fail("unexpected physical audio or remote API")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    for obj, attr in [(audio, "play"), (audio, "record"), (live_input, "capture"),
                      (service, "_post"), (service, "encode"), (service, "decode")]:
        monkeypatch.setattr(obj, attr, blocked)


def ask(command, *, kind="command", now=NOW, own_key=None, **args):
    name = command if kind == "command" else process.TOOL + command.replace("-", "_")
    args.setdefault("method", "hop")
    request = {"aamio_addon": 2, "kind": kind, "name": name, "arguments": args,
               "own_key": own_key, "aamio": {"contact": 1}}
    return process.handle(request, clock=lambda: now)["result"]


def wav(*texts):
    return codec.wav(b"".join(hop.encode(text.encode())[44:] for text in texts))


def test_plain_file_is_local_and_unsigned(tmp_path):
    path = tmp_path / "plain.wav"
    out = ask("broadcast", address=ADDRESS, name="local", out=str(path), engine=None)
    assert out["status"] == "written" and out["engine"] == "local"
    decoded = ask("decode", file=str(path), kind="tool")
    assert decoded["status"] == "heard" and decoded["card"]["name"] == "local"
    assert decoded["signature"] == "unverified" and "signed" not in decoded
    assert decoded["integrity"] == "crc16" and decoded["protocol"] == "aamio-hop-v1"
    assert ask("broadcast", address=ADDRESS, out=str(path))["reason"] == "out_exists"


def test_signed_pair_in_one_file(tmp_path):
    path = tmp_path / "pair.wav"
    out = ask("broadcast-signed", card=CARD, proof=PROOF, kind="tool", own_key=KEY, out=str(path))
    assert out["status"] == "written" and out["engine"] == "local"
    assert out["proof_mode"] == out["mode"] == "audible" and out["duration_seconds"] <= 60
    assert path.read_bytes() == wav(CARD, PROOF)
    result = ask("decode", file=str(path), mode="auto", engine="local")
    assert result["signature"] == "verified" and result["signed_by"] == KEY
    assert result["signed"] == {"card": CARD, "proof": PROOF}
    assert result["method"] == "hop" and result["engine"] == "local"


@pytest.mark.parametrize(("case", "state"), [
    ("missing", "unverified"), ("early", "unverified"), ("truncated", "unverified"),
    ("foreign", "invalid_proof"), ("intervening", "unverified")])
def test_cannot_confirm_without_a_matching_later_proof(case, state):
    if case == "truncated":
        data = codec.wav(wav(CARD, PROOF)[44:-350000])
    elif case == "intervening":
        data = wav(CARD, "aamio:scope/" + ADDRESS, PROOF)
    elif case == "early":
        data = wav(PROOF, CARD)
    elif case == "foreign":
        data = wav(CARD, WRONG)
    else:
        data = wav(CARD)
    result = process._heard(data, "auto", "command", blocked, NOW, "local", method="hop")
    assert result["signature"] == state and "signed" not in result and "signed_by" not in result


@pytest.mark.parametrize("engine", ["local", "live"])
def test_microphone_window_and_early_live_return(monkeypatch, engine):
    data = wav(CARD, PROOF)

    def record(seconds, path):
        assert seconds == 60
        Path(path).write_bytes(data)
        return "fixture"

    def capture(seconds, on_chunk, *, max_seconds):
        assert seconds == max_seconds == 60
        samples = codec.parse_wav(data, max_seconds=60)["samples"]
        for i in range(0, len(samples), 4800):
            if on_chunk(48000, samples[i:i + 4800]):
                return (i + 4800) / 48000
        pytest.fail("proof not detected")

    monkeypatch.setattr(audio, "record", record)
    monkeypatch.setattr(live_input, "capture", capture)
    result = ask("listen", engine=engine)
    assert result["signature"] == "verified" and result["engine"] == engine
    assert result["recorded_seconds"] <= 60 and result["integrity"] == "crc16"
    if engine == "live":
        assert result["recorded_seconds"] < 60


@pytest.mark.parametrize("command", ["broadcast", "broadcast-signed", "listen", "decode"])
def test_explicit_remote_and_wrong_band_rejected(command):
    options = {"address": ADDRESS, "card": CARD, "proof": PROOF}
    assert ask(command, **options, engine="aisense")["reason"] == "invalid_engine"
    assert ask(command, **options, mode="high")["reason"] == "invalid_mode"


def test_refused_proof_expiry_and_runtime_ownership():
    assert ask("broadcast-signed", card=CARD, proof=WRONG)["reason"] == "invalid_proof"
    assert ask("broadcast-signed", card=CARD, proof=PROOF, now=2000000000)["reason"] == "card_expired"
    denied = ask("broadcast-signed", card=CARD, proof=PROOF, kind="tool", own_key="other")
    assert denied["reason"] == "not_this_runtimes_card"
    result = process._heard(wav(CARD, PROOF), "audible", "command", blocked, 2000000121, "local", method="hop")
    assert result["status"] == "expired" and "signed" not in result


def test_file_and_capture_limits_unchanged_for_other_methods():
    assert ask("listen", method="fsk", seconds=41)["reason"] == "invalid_seconds"
    assert ask("listen", seconds=61)["reason"] == "invalid_seconds"
    data = codec.wav(bytes(48000 * 60 * 2))
    assert codec.parse_wav(data, max_seconds=60)["duration_seconds"] == 60
    with pytest.raises(codec.BadRecording):
        codec.parse_wav(data)
    for invalid in (codec.wav(bytes((48000 * 60 + 1) * 2)), data[:-1]):
        assert process._heard(invalid, "auto", "command", blocked, NOW, "local",
                              method="hop")["reason"] == "not_readable"


def test_manifest_and_probe():
    manifest = json.loads(Path(process.__file__).with_name("aamio-addon.json").read_text("utf8"))
    probe = process.handle({"kind": "probe", "aamio_addon": 2})["result"]
    assert probe["version"] == manifest["version"] == "0.9.0"
    assert all("hop" in spec["inputSchema"]["properties"]["method"]["enum"] for spec in manifest["tools"])
    assert process._method({}) == "fsk" and "hop" not in service.METHODS


def test_maximum_card_at_end_of_window(tmp_path):
    def b64(data):
        return base64.urlsafe_b64encode(data).decode().rstrip("=")

    key = SigningKey.generate()
    text = card.make(ADDRESS, "f" * 28, 2000000000, ["lan"], b64(bytes(key.verify_key)))
    assert len(text) == 128
    proof = card.PROOF_PREFIX + b64(key.sign(card.SIGNING_INPUT + text.encode()).signature)
    path = tmp_path / "max.wav"
    assert ask("broadcast-signed", card=text, proof=proof, out=str(path))["status"] == "written"
    data = path.read_bytes()[44:]
    path.write_bytes(codec.wav(bytes(60 * 96000 - len(data)) + data))
    assert ask("decode", file=str(path))["signature"] == "verified"


def test_hop_card_size_is_independent_of_transport_limit():
    oversized = CARD.replace("field", "x" * 29)
    assert len(oversized) == 129
    result = process._heard(wav(oversized), "auto", "command", blocked, NOW, "local", method="hop")
    assert result["status"] == "not_understood" and "card" not in result


def test_44100_hz_stereo_right_channel(tmp_path):
    # Resample synthetic audio to simulate the input device's alternate rate.
    raw = codec.parse_wav(wav(CARD))["samples"]
    stereo = array("h", [0]) * (len(raw) * 44100 // 48000 * 2)
    for i in range(len(stereo) // 2):
        stereo[i * 2 + 1] = raw[i * 48000 // 44100]
    if sys.byteorder != "little":
        stereo.byteswap()
    path = tmp_path / "stereo.wav"
    path.write_bytes(codec.wav(stereo.tobytes(), 44100, 2))
    result = ask("decode", file=str(path))
    assert result["signature"] == "unverified" and result["card"]["address"] == ADDRESS


def test_cli_roundtrip(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AAMIO_")}
    env.update(AAMIO_ADDONS="aamio_earshot", PYTHONDONTWRITEBYTECODE="1")
    # The core from this checkout, not one installed in the environment, and this add-on beside it.
    core = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = os.pathsep.join([core, str(Path(process.__file__).parents[1]), env.get("PYTHONPATH", "")])

    def call(*args, code=0):
        argv = [sys.executable, "-B", "-m", "aamio", "--home", str(tmp_path / "empty"),
                "--host", "http://127.0.0.1:9", "--no-archive", "addon", "earshot", *args, "--method", "hop"]
        result = subprocess.run(argv, env=env, cwd=tmp_path, capture_output=True, timeout=45)
        assert result.returncode == code, (result.stdout[-320:], result.stderr[-320:])
        return json.loads(result.stdout)

    path = str(tmp_path / "signed file.wav")
    assert call("broadcast-signed", CARD, PROOF, "--out", path)["status"] == "written"
    read = call("decode", path)
    assert read["signature"] == "verified" and read["engine"] == "local"
    assert read["signed"] == {"card": CARD, "proof": PROOF}
    output = str(tmp_path / "unsigned.wav")
    assert call("broadcast", ADDRESS, "--out", output)["status"] == "written"
    assert call("decode", output, "--engine", "local")["signature"] == "unverified"
    assert call("decode", path, "--engine", "aisense", code=2)["reason"] == "invalid_engine"

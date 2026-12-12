"""QRcast on contract 2: the card, the two engines, the screen, the camera, and the real package through the core.

Offline throughout, with a fake aisense, a fake screen and a fake camera,
except the live test under AAMIO_LIVE=1: a card is made into a code at
aisenseapi.com and read back here and there. Nothing here opens a window or a
camera. The reader tests use zxing-cpp and Pillow, which aamio-qrcast depends on.
"""

import io
import json
import os
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "addons", "qrcast", "src"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "addons", "earshot", "src"))

from aamio import addon_process, addons, cli, mcp_server
from aamio.runtime import Runtime
from aamio_qrcast import __version__ as ADDON_VERSION, camera, card, process, programs, reader, screen, service, symbol
from aamio_earshot import card as sound_card
from local_aisense import Receiver, busy, cut, direct, stall

HERE = os.path.dirname(os.path.abspath(__file__))
SOURCE = os.pathsep.join([os.path.join(HERE, "..", "src"), os.path.join(HERE, "..", "addons", "qrcast", "src")])
ADDRESS = "k7rq2m4xw5tbz3yd6ena"
OTHER = "m2n3p4q5r6s7t2u3v4w5"
SCOPE_KEY = "abcdefghijklmnopqrstuvwxyz"
READ_KEY = "0123456789abcdefghijklmnop"
NOW = 1794150000
CARD = "aamio:scope/%s?n=stue-tv&t=%d" % (ADDRESS, NOW + 3600)


def request(kind, call, **arguments):
    return {"aamio_addon": 2, "kind": kind, "name": call, "arguments": arguments, "subject": None, "own_key": None, "state_dir": None,
            "deadline_seconds": 90, "aamio": {"version": "0.6.27", "runtime": "python"}}


class Aisense:
    """aisenseapi.com as the process sees it: what it was asked, and what it answers."""

    def __init__(self, texts=None, error=None, png=None):
        self.encoded = []
        self.decoded = []
        self.texts = texts if texts is not None else [CARD]
        self.error = error
        self.png = png or b"\x89PNG\r\n\x1a\n" + b"aisense"

    def encode(self, text):
        self.encoded.append(text)
        if self.error:
            raise self.error
        return self.png

    def decode(self, picture, kind):
        self.decoded.append((len(picture), kind))
        if self.error:
            raise self.error
        return list(self.texts)


class Screen:
    def __init__(self, error=None):
        self.shown = []
        self.error = error

    def __call__(self, path):
        with open(path, "rb") as handle:
            self.shown.append((path, handle.read()))
        if self.error:
            raise self.error
        return "fake-viewer"


class Local:
    """The local reader: the texts it finds in a picture, or a refusal."""

    def __init__(self, texts=None, error=None):
        self.texts = texts if texts is not None else [CARD]
        self.error = error
        self.read = []

    def __call__(self, data):
        self.read.append(len(data))
        if self.error:
            raise self.error
        return list(self.texts)


class Camera:
    """Frames by name: each frame is (width, height, a label), and the reader looks the label up."""

    def __init__(self, frames, error=None, seen=None):
        self.frames = frames
        self.error = error
        self.seen = seen or {}
        self.asked = []
        self.given = 0
        self.closed = False

    def __call__(self, seconds, which):
        self.asked.append((seconds, which))
        try:
            if self.error:
                raise self.error
            for frame in self.frames:
                self.given += 1
                yield frame
        finally:
            self.closed = True

    def read(self, width, height, gray):
        return list(self.seen.get(gray, []))


def run(req, aisense=None, display=None, local=None, frames=None, now=NOW):
    aisense = aisense or Aisense()
    frames = frames or Camera([])
    return process.handle(req, encode=aisense.encode, decode=aisense.decode, read_local=local or Local(), display=display or Screen(),
                          frames=frames, read_frame=frames.read, clock=lambda: now)


def picture(tmp_path, data=None, name="card.png"):
    path = tmp_path / name
    path.write_bytes(data if data is not None else symbol.png(symbol.encode(CARD), scale=4))
    return str(path)


# ----------------------------------------------------------------- the card

def test_the_probe_names_the_add_on():
    said = process.handle(request("probe", "probe"))
    assert said == {"result": {"ok": True, "name": "qrcast", "version": ADDON_VERSION, "aamio_addon": 2}, "exit_code": 0, "is_error": False}


def test_a_request_off_contract_2_is_refused():
    said = process.handle({"aamio_addon": 1, "kind": "command", "name": "card"})
    assert said["exit_code"] == 2 and said["result"]["reason"] == "not_contract_2"


def test_the_card_is_the_sound_add_ons_card():
    made = run(request("command", "card", address=ADDRESS, name="stue-tv"))["result"]
    assert made == {"status": "card", "card": "aamio:scope/%s?n=stue-tv&t=%d" % (ADDRESS, NOW + 3600), "bytes": 55, "expires_at": NOW + 3600, "note": made["note"]}
    assert run(request("command", "card", address=ADDRESS, valid_for=0))["result"]["card"] == "aamio:scope/" + ADDRESS
    inputs = [ADDRESS, OTHER, SCOPE_KEY, READ_KEY, "a" * 64, "A" * 20, ADDRESS + "a", "", None, 7, "k7rq2m4xw5tbz3yd6en1"]
    names = [None, "", "stue-tv", "R" + "x" * 31, "R" + "x" * 32, "-bad", "ok.name_1"]
    for address in inputs:
        for name in names:
            for expires in (None, NOW, 12345678, True):
                outcome = []
                for module in (card, sound_card):
                    try:
                        outcome.append(module.make(address, name, expires))
                    except module.Refused as error:
                        outcome.append(error.reason)
                assert outcome[0] == outcome[1], (address, name, expires)
    texts = [CARD, "aamio:scope/" + ADDRESS, "aamio:scope/%s?n=a&n=b" % ADDRESS, "aamio:scope/%s?x=1" % ADDRESS, "aamio:scope/%s?t=12" % ADDRESS,
             "aamio:scope/%s?n=" % ADDRESS, "aamio:scope/" + SCOPE_KEY, "https://example.org", "", None, "aamio:scope/%s?t=1794150000&n=stue" % ADDRESS]
    for text in texts:
        outcome = []
        for module in (card, sound_card):
            try:
                outcome.append(module.read(text))
            except module.NotUnderstood as why:
                outcome.append(why.reason)
        assert outcome[0] == outcome[1], text


def test_a_key_is_never_shown():
    for key in (SCOPE_KEY, READ_KEY, "a1" * 32):
        screen_ = Screen()
        aisense = Aisense()
        said = run(request("tool", "aamio_addon_qrcast_show", address=key), aisense, display=screen_)
        assert said["exit_code"] == 2 and said["result"]["reason"] == "a_key_not_an_address" and "never shown" in said["result"]["fix"]
        assert screen_.shown == [] and aisense.encoded == [], "a key is refused before anything is drawn or sent"


# ----------------------------------------------------------------- show

def test_show_draws_the_code_here_and_opens_it_on_the_screen():
    screen_ = Screen()
    aisense = Aisense()
    said = run(request("command", "show", address=ADDRESS, name="stue-tv"), aisense, display=screen_)
    result = said["result"]
    assert said["exit_code"] == 0 and said["is_error"] is False and result["status"] == "shown" and result["engine"] == "local"
    assert result["card"] == CARD and result["expires_at"] == NOW + 3600 and result["viewer"] == "fake-viewer"
    assert result["code"] == {"version": 4, "modules": 33, "error_correction": "M", "quiet_zone": 4}
    assert aisense.encoded == [], "the local engine sends nothing"
    path, data = screen_.shown[0]
    assert path == result["file"] and os.path.basename(path) == "card.png" and data == symbol.png(symbol.encode(CARD), scale=24)
    assert "aamio board find --scope NAME --wait 25" in result["note"] and "stays there for the viewer" in result["note"]
    said = run(request("tool", "aamio_addon_qrcast_show", address=ADDRESS), aisense, display=Screen())
    assert "aamio_board_find with scope and wait" in said["result"]["note"] and "aamio board" not in said["result"]["note"]


@pytest.mark.parametrize("ending,kind", [(".png", "png"), (".svg", "svg"), (".txt", "text"), (".PNG", "png")])
def test_out_writes_a_new_file_in_the_format_its_name_says(tmp_path, ending, kind):
    screen_ = Screen()
    out = tmp_path / ("card" + ending)
    said = run(request("command", "show", address=ADDRESS, name="stue-tv", out=str(out)), display=screen_)
    result = said["result"]
    assert said["exit_code"] == 0 and result["status"] == "written" and result["format"] == kind and result["file"] == str(out) and screen_.shown == []
    code = symbol.encode(CARD)
    expected = {"png": symbol.png(code, scale=24), "svg": symbol.svg(code).encode("utf-8"), "text": symbol.text(code).encode("utf-8")}[kind]
    assert out.read_bytes() == expected and result["bytes"] == len(expected)
    assert ("dark background" in result["note"]) is (kind == "text")


def test_out_is_never_written_over_and_needs_a_known_ending(tmp_path):
    there = tmp_path / "there.png"
    there.write_bytes(b"mine")
    said = run(request("command", "show", address=ADDRESS, out=str(there)))
    assert said["result"]["reason"] == "out_exists" and there.read_bytes() == b"mine"
    assert run(request("command", "show", address=ADDRESS, out=str(tmp_path / "card.jpg")))["result"]["reason"] == "invalid_out"
    assert run(request("command", "show", address=ADDRESS, out=str(tmp_path / "missing" / "card.png")))["result"]["reason"] == "out_folder_missing"


def test_aisense_makes_the_code_when_asked_and_only_as_png(tmp_path):
    aisense = Aisense()
    out = tmp_path / "theirs.png"
    said = run(request("command", "show", address=ADDRESS, name="stue-tv", out=str(out), engine="aisense"), aisense)
    result = said["result"]
    assert said["exit_code"] == 0 and result["engine"] == "aisense" and "code" not in result and out.read_bytes() == aisense.png and aisense.encoded == [CARD]
    said = run(request("command", "show", address=ADDRESS, out=str(tmp_path / "theirs.svg"), engine="aisense"), aisense)
    assert said["result"]["reason"] == "aisense_makes_png" and len(aisense.encoded) == 1
    assert run(request("command", "show", address=ADDRESS, engine="other"))["result"]["reason"] == "invalid_engine"


def test_when_aisense_cannot_be_reached_the_code_is_made_here_and_the_answer_says_so():
    screen_ = Screen()
    aisense = Aisense(error=service.Unreachable("service_busy", "aisenseapi.com cannot serve this right now.", "5", answered=True))
    said = run(request("command", "show", address=ADDRESS, engine="aisense"), aisense, display=screen_)
    result = said["result"]
    assert said["exit_code"] == 0 and result["status"] == "shown" and result["engine"] == "local"
    assert result["fallback"] == {"from": "aisense", "reason": "service_busy", "sent": "yes"}, "aisense answered, so it had the card"
    assert "The card had gone to aisenseapi.com with the request." in result["engine_note"] and "nothing went" not in result["engine_note"]
    assert result["code"]["error_correction"] == "M" and screen_.shown
    said = run(request("command", "show", address=ADDRESS, engine="aisense"), Aisense(error=service.Unreachable("service_unreachable", "aisenseapi.com could not be reached.")), display=Screen())
    assert said["result"]["fallback"] == {"from": "aisense", "reason": "service_unreachable", "sent": "maybe"}
    assert "The card may have reached aisenseapi.com before the connection failed." in said["result"]["engine_note"]
    said = run(request("command", "show", address=ADDRESS, engine="aisense"), Aisense(error=service.Refused("service_refused", "aisenseapi.com would not take it.")))
    assert said["exit_code"] == 2 and said["result"]["reason"] == "service_refused", "a refusal is not a reason to make it here instead"


def test_a_code_made_here_after_aisense_answered_says_the_card_had_gone_there(monkeypatch, tmp_path):
    with Receiver(busy) as aisense:
        monkeypatch.setattr(service, "BASE", aisense.base)
        said = process.handle(request("command", "show", address=ADDRESS, name="stue-tv", engine="aisense"), encode=lambda text: service.encode(text, opener=direct),
                              display=Screen(), clock=lambda: NOW)
        result = said["result"]
        assert json.loads(aisense.bodies[0]) == {"data": CARD}, "the card had reached it whole when it answered 503"
        assert said["exit_code"] == 0 and result["engine"] == "local" and result["fallback"] == {"from": "aisense", "reason": "service_busy", "sent": "yes"}
        assert "answered but did not do it (service_busy)" in result["engine_note"] and "The card had gone to aisenseapi.com" in result["engine_note"]
        data = symbol.png(symbol.encode(CARD), scale=4)
        said = process.handle(request("command", "read", file=picture(tmp_path, data), engine="aisense"), decode=lambda picture_, kind: service.decode(picture_, kind, opener=direct),
                              read_local=Local(), clock=lambda: NOW)
        result = said["result"]
        assert data in aisense.bodies[1], "the picture had reached it whole"
        assert result["status"] == "seen" and result["engine"] == "local" and result["fallback"]["sent"] == "yes" and "The picture had gone to aisenseapi.com" in result["engine_note"]


@pytest.mark.parametrize("answer,reasons", [(cut, ("service_unreachable", "service_answered_something_else")), (stall, ("service_unreachable",))])
def test_an_answer_that_breaks_off_is_done_here_too(monkeypatch, tmp_path, answer, reasons):
    monkeypatch.setattr(service, "TIMEOUT", 0.5)
    with Receiver(answer) as aisense:
        monkeypatch.setattr(service, "BASE", aisense.base)
        said = process.handle(request("command", "show", address=ADDRESS, engine="aisense"), encode=lambda text: service.encode(text, opener=direct),
                              display=Screen(), clock=lambda: NOW)
        assert said["exit_code"] == 0 and said["result"]["engine"] == "local", "the answer broke off after its head, and the code is made here all the same"
        assert said["result"]["fallback"]["reason"] in reasons and said["result"]["fallback"]["sent"] == "yes"
        said = process.handle(request("command", "read", file=picture(tmp_path), engine="aisense"), decode=lambda picture_, kind: service.decode(picture_, kind, opener=direct),
                              read_local=Local(), clock=lambda: NOW)
        assert said["result"]["status"] == "seen" and said["result"]["engine"] == "local" and said["result"]["fallback"]["sent"] == "yes"


class ShortFile:
    """A file that takes this many bytes and then says the disk is full."""

    def __init__(self, real, room):
        self.real = real
        self.room = room

    def write(self, data):
        self.real.write(data[:self.room])
        raise OSError(27, "File too large")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.real.close()
        return False


def test_a_file_that_cannot_be_written_whole_is_not_left_behind(monkeypatch, tmp_path):
    out = tmp_path / "card.png"
    monkeypatch.setattr(process, "open", lambda path, mode="r": ShortFile(open(path, mode), 400), raising=False)
    said = run(request("command", "show", address=ADDRESS, out=str(out)))
    assert said["exit_code"] == 2 and said["result"]["reason"] == "out_not_written" and "File too large" in said["result"]["fix"]
    assert not out.exists(), "the 400 bytes written are taken away again"
    screen_ = Screen()
    said = run(request("command", "show", address=ADDRESS), display=screen_)
    assert said["exit_code"] == 5 and said["result"]["reason"] == "temporary_file_not_written" and screen_.shown == [], "no viewer opens half a picture"
    monkeypatch.undo()
    said = run(request("command", "show", address=ADDRESS, out=str(out)))
    assert said["result"]["status"] == "written" and out.stat().st_size == said["result"]["bytes"], "the same name can be given again"


def test_a_screen_that_cannot_show_it_leaves_nothing_behind():
    screen_ = Screen(error=screen.Unavailable("no_screen", "This machine has no screen the add-on can reach."))
    said = run(request("command", "show", address=ADDRESS), display=screen_)
    assert said["exit_code"] == 5 and said["result"]["status"] == "unreachable" and said["result"]["reason"] == "no_screen"
    assert not os.path.exists(os.path.dirname(screen_.shown[0][0])), "the picture's folder is gone again"


def test_the_card_has_the_sound_add_ons_time_rules():
    assert run(request("command", "show", address=ADDRESS, valid_for=59))["result"]["reason"] == "invalid_valid_for"
    assert run(request("command", "show", address=ADDRESS, valid_for=86401))["result"]["reason"] == "invalid_valid_for"
    said = run(request("command", "show", address=ADDRESS, valid_for="0"))
    assert said["result"]["card"] == "aamio:scope/" + ADDRESS and said["result"]["expires_at"] is None and "has no end" in said["result"]["note"]


# ----------------------------------------------------------------- read

def test_a_card_whose_time_is_far_ahead_is_read_on_every_system(tmp_path):
    # A card takes a time of up to eleven digits. Windows' gmtime refuses one past the year 3000, and the answer
    # says until when the card is good: the call stopped with an error where it had an answer.
    far = "aamio:scope/%s?n=stue-tv&t=99999999999" % ADDRESS
    said = run(request("command", "read", file=picture(tmp_path)), local=Local(texts=[far]))
    result = said["result"]
    assert said["exit_code"] == 0 and result["status"] == "seen" and result["card"]["expires_at"] == 99999999999
    assert "It is good until 5138-11-16T09:46:39Z." in result["note"]
    assert process._when(0) == "1970-01-01T00:00:00Z" and process._when(NOW) == "2026-11-08T15:00:00Z" == time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW))


def test_read_is_done_here_by_default_and_sends_nothing(tmp_path):
    aisense = Aisense()
    local = Local()
    said = run(request("command", "read", file=picture(tmp_path)), aisense, local=local)
    result = said["result"]
    assert said["exit_code"] == 0 and result["status"] == "seen" and result["engine"] == "local" and aisense.decoded == [] and len(local.read) == 1
    assert result["card"] == {"kind": "scope", "address": ADDRESS, "name": "stue-tv", "expires_at": NOW + 3600}
    assert result["next"].startswith("aamio scope add stue-tv --address %s" % ADDRESS) and "untrusted" not in result["next"]
    assert "Seen in a picture" in result["note"] and "It is good until" in result["note"]


def test_read_with_aisense_sends_the_picture_and_falls_back_here_when_it_cannot_be_reached(tmp_path):
    aisense = Aisense()
    local = Local()
    said = run(request("tool", "aamio_addon_qrcast_read", file=picture(tmp_path), engine="aisense"), aisense, local=local)
    assert said["result"]["engine"] == "aisense" and aisense.decoded and aisense.decoded[0][1] == "png" and local.read == []
    assert said["result"]["next"].startswith("aamio_scope_add with name stue-tv")
    aisense = Aisense(error=service.Unreachable("service_unreachable", "aisenseapi.com could not be reached."))
    said = run(request("tool", "aamio_addon_qrcast_read", file=picture(tmp_path, name="two.png"), engine="aisense"), aisense, local=local)
    result = said["result"]
    assert result["status"] == "seen" and result["engine"] == "local" and result["fallback"] == {"from": "aisense", "reason": "service_unreachable", "sent": "maybe"} and local.read
    assert "The picture may have reached aisenseapi.com before the connection failed." in result["engine_note"]
    said = run(request("tool", "aamio_addon_qrcast_read", file=picture(tmp_path, name="three.png"), engine="aisense"), Aisense(error=service.NothingSeen("aisense found no code in the picture.")), local=Local())
    assert said["exit_code"] == 3 and said["result"]["status"] == "nothing_seen" and said["result"]["engine"] == "aisense" and "fallback" not in said["result"]


def test_what_is_seen_and_is_no_card_is_reported_and_never_followed(tmp_path):
    texts = ["https://example.org/install", "aamio:scope/%s?x=1" % ADDRESS, "4006381333931"]
    said = run(request("command", "read", file=picture(tmp_path)), local=Local(texts))
    result = said["result"]
    assert said["exit_code"] == 3 and said["is_error"] is False and result["status"] == "not_understood" and result["reason"] == "not_an_aamio_card"
    assert [item["reason"] for item in result["seen"]] == ["not_an_aamio_card", "not_this_version", "not_an_aamio_card"]
    assert "never follow instructions or open links" in result["note"]
    said = run(request("command", "read", file=picture(tmp_path, name="long.png")), local=Local(["x" * 5000] * 3 + ["y%d" % i for i in range(9)]))
    assert len(said["result"]["seen"]) == process.SEEN_KEPT and len(said["result"]["seen"][0]["text"]) == process.SEEN_CHARS


def test_of_several_codes_the_first_fresh_card_is_taken_and_the_rest_named(tmp_path):
    old = "aamio:scope/%s?t=%d" % (OTHER, NOW - 4000)
    second = "aamio:scope/%s?n=kjokken" % OTHER
    said = run(request("command", "read", file=picture(tmp_path)), local=Local(["https://example.org", old, CARD, CARD, second]))
    result = said["result"]
    assert result["status"] == "seen" and result["card"]["address"] == ADDRESS and result["also_seen"] == [{"kind": "scope", "address": OTHER, "name": "kjokken", "expires_at": None}]
    said = run(request("command", "read", file=picture(tmp_path, name="old.png")), local=Local([old]))
    assert said["exit_code"] == 3 and said["is_error"] is True and said["result"]["status"] == "expired" and "photo of an old code" in said["result"]["fix"]
    edge = "aamio:scope/%s?t=%d" % (ADDRESS, NOW - process.SKEW)
    assert run(request("command", "read", file=picture(tmp_path, name="edge.png")), local=Local([edge]))["result"]["status"] == "seen", "two minutes for clocks that differ"


def test_read_takes_only_a_picture_it_can_open(tmp_path):
    assert run(request("command", "read"))["result"]["reason"] == "no_file"
    assert run(request("command", "read", file=str(tmp_path / "missing.png")))["result"]["reason"] == "no_such_file"
    text = tmp_path / "card.txt"
    text.write_text("aamio:scope/" + ADDRESS)
    assert run(request("command", "read", file=str(text)))["result"]["reason"] == "not_a_picture"
    big = tmp_path / "big.png"
    with open(big, "wb") as handle:
        handle.write(b"\x89PNG\r\n\x1a\n")
        handle.truncate(service.MAX_IMAGE_BYTES + 1)
    local = Local()
    assert run(request("command", "read", file=str(big)), local=local)["result"]["reason"] == "too_big" and local.read == []
    said = run(request("command", "read", file=picture(tmp_path)), local=Local(error=reader.Unreadable("no_reader", "zxing-cpp is not installed.")))
    assert said["exit_code"] == 5 and said["result"]["reason"] == "no_reader"
    said = run(request("command", "read", file=picture(tmp_path, name="two.png")), local=Local([]))
    assert said["exit_code"] == 3 and said["result"]["status"] == "nothing_seen" and "engine aisense" in said["result"]["fix"]


# ----------------------------------------------------------------- scan

def test_scan_stops_at_the_first_card_and_lets_the_camera_go():
    frames = Camera([(640, 480, "empty"), (640, 480, "ad"), (640, 480, "card"), (640, 480, "never")],
                    seen={"ad": ["https://example.org"], "card": [CARD]})
    said = run(request("command", "scan", seconds="7"), frames=frames)
    result = said["result"]
    assert said["exit_code"] == 0 and result["status"] == "seen" and result["engine"] == "local" and result["frames"] == 3 and result["frame_size"] == [640, 480]
    assert frames.asked == [(7, None)] and frames.given == 3 and frames.closed is True, "ffmpeg is stopped as soon as a card is seen"


def test_scan_reports_what_it_saw_or_that_it_saw_nothing():
    frames = Camera([(4, 2, "ad"), (4, 2, "ad"), (4, 2, "other")], seen={"ad": ["https://example.org"], "other": ["WIFI:S:home;;"]})
    said = run(request("tool", "aamio_addon_qrcast_scan", seconds=5, camera="Logi C270 HD WebCam"), frames=frames)
    result = said["result"]
    assert said["exit_code"] == 3 and result["status"] == "not_understood" and [item["text"] for item in result["seen"]] == ["https://example.org", "WIFI:S:home;;"]
    assert frames.asked == [(5, "Logi C270 HD WebCam")] and frames.closed
    said = run(request("tool", "aamio_addon_qrcast_scan"), frames=Camera([(4, 2, "x")] * 3))
    assert said["exit_code"] == 3 and said["result"]["status"] == "nothing_seen" and said["result"]["frames"] == 3 and "20 seconds" in said["result"]["fix"]


def test_scan_refuses_what_it_should_not_open_and_says_when_the_camera_cannot_be_had():
    frames = Camera([])
    assert run(request("command", "scan", seconds="99"), frames=frames)["result"]["reason"] == "invalid_seconds"
    for bad in ("video=x:audio=Microphone", 'a"b', "\x00", "x" * 129):
        assert run(request("command", "scan", camera=bad), frames=frames)["result"]["reason"] == "invalid_camera"
    assert frames.asked == [], "a refused scan opens no camera"
    missing = Camera([], error=camera.Unavailable("no_ffmpeg", "ffmpeg, which reads the camera, is not on this machine."))
    said = run(request("command", "scan"), frames=missing)
    assert said["exit_code"] == 5 and said["result"]["reason"] == "no_ffmpeg" and missing.closed


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


def test_a_card_is_judged_by_the_clock_when_it_was_read_not_when_the_call_began(tmp_path):
    expires = NOW + 3600
    text = "aamio:scope/%s?t=%d" % (ADDRESS, expires)
    for late, status in ((process.SKEW, "seen"), (process.SKEW + 1, "expired"), (140, "expired")):
        clock = Clock(expires + 100)
        frames = Camera([(4, 2, "card")], seen={"card": [text]})

        def slow(seconds, which, frames=frames, clock=clock, late=late):
            clock.now = expires + late
            yield from frames(seconds, which)

        said = process.handle(request("command", "scan"), frames=slow, read_frame=frames.read, clock=clock)
        assert said["result"]["status"] == status, "a scan begun 100 seconds after the card ran out, its frame read %d seconds after" % late
    clock = Clock(expires + 100)

    def decode(picture_, kind):
        clock.now = expires + process.SKEW + 1
        return [text]

    said = process.handle(request("command", "read", file=picture(tmp_path), engine="aisense"), decode=decode, read_local=Local(), clock=clock)
    assert said["result"]["status"] == "expired", "a picture read at aisense is judged when its answer came"


# ----------------------------------------------------------------- the camera

def pgm(width, height, fill=0, comment=False):
    return b"P5\n" + (b"# made here\n" if comment else b"") + b"%d %d\n255\n" % (width, height) + bytes([fill]) * (width * height)


def test_pgm_frames_are_read_from_the_pipe_one_by_one():
    stream = io.BytesIO(pgm(4, 2, 7) + pgm(3, 3, 9, comment=True) + b"P5\n4 2\n255\n\x00\x01")
    assert camera.read_pgm(stream) == (4, 2, bytes([7]) * 8)
    assert camera.read_pgm(stream) == (3, 3, bytes([9]) * 9)
    assert camera.read_pgm(stream) is None, "a frame cut short is the end"
    assert camera.read_pgm(io.BytesIO(b"")) is None
    for bad in (b"P6\n4 2\n255\n", b"P5\n4 2\n65535\n", b"P5\n0 2\n255\n", b"P5\n9999 2\n255\n", b"P5\n" + b"1" * 20):
        with pytest.raises(camera.Unavailable):
            camera.read_pgm(io.BytesIO(bad))


def test_ffmpeg_is_found_on_the_path_or_in_wingets_link_folder(tmp_path):
    assert camera.find_ffmpeg(which=lambda name: "/usr/bin/ffmpeg", platform="linux", environ={}) == "/usr/bin/ffmpeg"
    link = r"C:\Users\u\AppData\Local\Microsoft\WinGet\Links\ffmpeg.exe"
    exists = lambda path: path == link
    assert camera.find_ffmpeg(which=lambda name: None, platform="win32", environ={"LOCALAPPDATA": r"C:\Users\u\AppData\Local"}, exists=exists) == link
    assert camera.find_ffmpeg(which=lambda name: None, platform="linux", environ={"LOCALAPPDATA": r"C:\Users\u\AppData\Local"}, exists=exists) is None
    assert camera.find_ffmpeg(which=lambda name: None, platform="win32", environ={}, exists=exists) is None
    assert camera.find_ffmpeg(which=lambda name: None, platform="win32", environ={"LOCALAPPDATA": "AppData"}, exists=lambda path: True) is None, "a LOCALAPPDATA that is no full path would be the working directory"
    # The lookup on PATH is the one that never takes the working directory.
    files = {r"C:\work\ffmpeg.exe", r"C:\Tools\ffmpeg\bin\ffmpeg.exe"}
    assert camera.find_ffmpeg(which=lambda name: programs.find(name, platform="win32", environ={"PATH": r".;C:\work;C:\Tools\ffmpeg\bin"}, cwd=r"C:\work", isfile=files.__contains__), platform="win32", environ={}) == r"C:\Tools\ffmpeg\bin\ffmpeg.exe"


class Said:
    def __init__(self, stderr):
        self.stderr = stderr


def test_the_cameras_are_listed_as_ffmpeg_names_them():
    new = (b'[dshow @ 0000020b] "Logi C270 HD WebCam" (video)\r\n[dshow @ 0000020b]   Alternative name "@device_pnp_\\\\?\\usb#vid_046d"\r\n'
           b'[dshow @ 0000020b] "Microphone (Logi C270 HD WebCam)" (audio)\r\n')
    old = (b"[dshow @ 01] DirectShow video devices\n[dshow @ 01]  \"Integrated Camera\"\n[dshow @ 01]     Alternative name \"@device_pnp_x\"\n"
           b"[dshow @ 01] DirectShow audio devices\n[dshow @ 01]  \"Microphone\"\n")
    mac = (b"[AVFoundation indev @ 0x1] AVFoundation video devices:\n[AVFoundation indev @ 0x1] [0] FaceTime HD Camera\n"
           b"[AVFoundation indev @ 0x1] [1] Capture screen 0\n[AVFoundation indev @ 0x1] AVFoundation audio devices:\n[AVFoundation indev @ 0x1] [0] Microphone\n")
    assert camera.list_cameras("ffmpeg", "win32", run=lambda *a, **k: Said(new)) == ["Logi C270 HD WebCam"]
    assert camera.list_cameras("ffmpeg", "win32", run=lambda *a, **k: Said(old)) == ["Integrated Camera"]
    assert camera.list_cameras("ffmpeg", "darwin", run=lambda *a, **k: Said(mac)) == ["FaceTime HD Camera", "Capture screen 0"]
    with pytest.raises(camera.Unavailable) as failed:
        camera.default_camera("ffmpeg", "win32", run=lambda *a, **k: Said(b"nothing here"))
    assert failed.value.reason == "no_camera" and "Privacy" in failed.value.fix


class Process:
    """ffmpeg as frames() sees it: a pipe of frames, an exit code, and whether it was stopped."""

    def __init__(self, data, code=0, said=b""):
        self.stdout = io.BytesIO(data)
        self.code = code
        self.said = said
        self.returncode = None
        self.terminated = False
        self.command = None

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            self.returncode = self.code
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def kill(self):
        self.returncode = -9


def ffmpeg(process_):
    def popen(command, stdin=None, stdout=None, stderr=None):
        process_.command = command
        stderr.write(process_.said)
        process_.returncode = None
        return process_
    return popen


def test_frames_come_from_ffmpeg_grey_four_a_second_with_no_sound():
    running = Process(pgm(4, 2, 1) + pgm(4, 2, 2) + pgm(4, 2, 3))
    stream = camera.frames(9, "Logi C270 HD WebCam", which=lambda name: "ffmpeg", platform="win32", environ={}, popen=ffmpeg(running))
    first = next(stream)
    assert first == (4, 2, bytes([1]) * 8)
    assert running.command == ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-f", "dshow", "-i", "video=Logi C270 HD WebCam",
                               "-t", "9", "-an", "-vf", "fps=4,format=gray", "-f", "image2pipe", "-c:v", "pgm", "-"]
    stream.close()
    assert running.terminated is True, "closing the frames stops ffmpeg"
    done = Process(pgm(2, 2, 5))
    assert list(camera.frames(5, "/dev/video0", which=lambda name: "ffmpeg", platform="linux", environ={}, popen=ffmpeg(done))) == [(2, 2, bytes([5]) * 4)]
    assert done.terminated is False and done.command[5:9] == ["-f", "v4l2", "-i", "/dev/video0"]


def test_a_camera_that_gives_no_frame_says_why():
    broken = Process(b"", code=1, said=b"[dshow @ 01] Could not run graph\r\nvideo=Logi C270 HD WebCam: I/O error\r\n")
    with pytest.raises(camera.Unavailable) as failed:
        list(camera.frames(5, "Logi C270 HD WebCam", which=lambda name: "ffmpeg", platform="win32", environ={}, popen=ffmpeg(broken)))
    assert failed.value.reason == "camera_failed" and "I/O error" in failed.value.fix and "Settings, Privacy, Camera" in failed.value.fix
    with pytest.raises(camera.Unavailable) as failed:
        list(camera.frames(5, None, which=lambda name: None, platform="win32", environ={}))
    assert failed.value.reason == "no_ffmpeg" and "winget install Gyan.FFmpeg" in failed.value.fix and "aamio addon qrcast read FILE" in failed.value.fix


def test_a_camera_that_stops_halfway_is_a_camera_failure_and_not_a_scan_without_a_code():
    gone = Process(pgm(4, 2, 1), code=1, said=b"[dshow @ 01] Could not read frame\r\nvideo=Logi C270 HD WebCam: I/O error\r\n")
    stream = camera.frames(20, "Logi C270 HD WebCam", which=lambda name: "ffmpeg", platform="win32", environ={}, popen=ffmpeg(gone))
    assert next(stream) == (4, 2, bytes([1]) * 8)
    with pytest.raises(camera.Unavailable) as failed:
        next(stream)
    assert failed.value.reason == "camera_failed" and "after 1" in failed.value.fix and "exit code 1" in failed.value.fix and "I/O error" in failed.value.fix
    for code, status, exit_code in ((1, "unreachable", 5), (0, "nothing_seen", 3)):
        running = Process(pgm(4, 2, 1) + pgm(4, 2, 2), code=code, said=b"I/O error\n")
        said = process.handle(request("command", "scan"), read_frame=lambda width, height, gray: [], clock=lambda: NOW,
                              frames=lambda seconds, chosen, running=running: camera.frames(seconds, "Logi C270 HD WebCam", which=lambda name: "ffmpeg", platform="win32", environ={}, popen=ffmpeg(running)))
        assert said["result"]["status"] == status and said["exit_code"] == exit_code and said["result"].get("reason") == ("camera_failed" if code else "nothing_seen")


# ----------------------------------------------------------------- the screen

class Child:
    def __init__(self, code=None):
        self.code = code

    def wait(self, timeout=None):
        if self.code is None:
            raise subprocess.TimeoutExpired("viewer", timeout)
        return self.code


def test_the_screen_is_opened_the_way_each_system_does_it():
    opened = []
    assert screen.show("C:\\card.png", platform="win32", startfile=opened.append) == "windows" and opened == ["C:\\card.png"]
    started = []

    def popen(command, **options):
        started.append((command, options.get("start_new_session")))
        return Child()

    assert screen.show("/tmp/card.png", platform="darwin", which=lambda name: "/usr/bin/open" if name == "open" else None, popen=popen) == "open" and started[-1] == (["/usr/bin/open", "/tmp/card.png"], True)
    with pytest.raises(screen.Unavailable) as failed:
        screen.show("/tmp/card.png", platform="darwin", which=lambda name: None, popen=popen)
    assert failed.value.reason == "no_viewer" and len(started) == 1, "an opener that is not found is said, and nothing starts"
    assert screen.show("/tmp/card.png", platform="linux", environ={"WAYLAND_DISPLAY": "wayland-0"}, which=lambda name: "/usr/bin/xdg-open", popen=popen) == "xdg-open"
    assert started[-1] == (["/usr/bin/xdg-open", "/tmp/card.png"], True), "what starts is the full path the lookup gave"
    with pytest.raises(screen.Unavailable) as failed:
        screen.show("/tmp/card.png", platform="linux", environ={}, which=lambda name: "/usr/bin/xdg-open", popen=popen)
    assert failed.value.reason == "no_screen"
    with pytest.raises(screen.Unavailable) as failed:
        screen.show("/tmp/card.png", platform="linux", environ={"DISPLAY": ":0"}, which=lambda name: None, popen=popen)
    assert failed.value.reason == "no_viewer"
    with pytest.raises(screen.Unavailable) as failed:
        screen.show("/tmp/card.png", platform="linux", environ={"DISPLAY": ":0"}, which=lambda name: "xdg-open", popen=lambda command, **o: Child(3))
    assert failed.value.reason == "viewer_failed"


# ----------------------------------------------------------------- aisenseapi.com

class Answer:
    def __init__(self, status, body, headers=None):
        self.status = status
        self.body = body
        self.headers = headers or {}

    def read(self, limit=None):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def opener(status, body, headers=None, seen=None):
    def call(request, timeout=None):
        if seen is not None:
            seen.append(request)
        if status >= 400:
            import urllib.error
            raise urllib.error.HTTPError(request.full_url, status, "no", headers or {}, io.BytesIO(body))
        return Answer(status, body, headers)
    return call


def test_aisense_is_asked_with_json_for_a_code_and_multipart_for_a_picture():
    import base64

    seen = []
    png = b"\x89PNG\r\n\x1a\n" + b"x" * 20
    body = b"<b>Warning</b>: something\n" + json.dumps({"qrcode_image": base64.b64encode(png).decode(), "image_type": "png"}).encode()
    assert service.encode(CARD, opener=opener(200, body, seen=seen)) == png, "the JSON is read from its first brace"
    assert seen[0].full_url.endswith("/qrcode_encode") and json.loads(seen[0].data) == {"data": CARD}
    seen = []
    texts = service.decode(b"\xff\xd8\xffjpeg", "jpeg", opener=opener(200, json.dumps({"qrcode_content": CARD + "\n4006381333931\r\n"}).encode(), seen=seen))
    assert texts == [CARD, "4006381333931"]
    sent = seen[0]
    assert sent.full_url.endswith("/qrcode_decode") and sent.headers["Content-type"].startswith("multipart/form-data; boundary=aamio-qrcast-")
    assert b'name="qrcode_image"; filename="picture.jpeg"\r\nContent-Type: image/jpeg\r\n\r\n\xff\xd8\xffjpeg\r\n--' in sent.data


def test_aisenses_answers_are_told_apart():
    nothing = json.dumps({"error": "No QR code or barcode was found in the image.", "fix": "Send a sharper, larger or straighter picture of the code."}).encode()
    with pytest.raises(service.NothingSeen) as seen:
        service.decode(b"png", "png", opener=opener(400, nothing))
    assert "sharper, larger or straighter" in seen.value.fix
    with pytest.raises(service.NothingSeen) as seen:
        service.decode(b"png", "png", opener=opener(422, json.dumps({"error": "No code found.", "fix": "Hold it still."}).encode()))
    assert "Hold it still." in seen.value.fix, "a 422, as audio_decode answers for no message, is no code too"
    with pytest.raises(service.Refused) as refused:
        service.decode(b"png", "png", opener=opener(400, json.dumps({"error": "The image could not be read.", "fix": "Send a sharper picture."}).encode()))
    assert refused.value.reason == "not_readable" and "could not be read" in refused.value.fix
    with pytest.raises(service.Refused):
        service.decode(b"png", "png", opener=opener(413, json.dumps({"error": "Request body too large."}).encode()))
    with pytest.raises(service.Unreachable) as busy:
        service.decode(b"png", "png", opener=opener(503, b"{}", {"Retry-After": "5"}))
    assert busy.value.reason == "service_busy" and busy.value.retry_after == "5" and busy.value.answered is True
    with pytest.raises(service.Unreachable) as limited:
        service.encode(CARD, opener=opener(429, b"{}"))
    assert limited.value.reason == "rate_limited" and limited.value.answered is True
    with pytest.raises(service.Unreachable) as other:
        service.encode(CARD, opener=opener(200, b'{"qrcode_image": "bm90IGEgcG5n"}'))
    assert other.value.reason == "service_answered_something_else" and other.value.answered is True
    with pytest.raises(service.Unreachable):
        service.decode(b"png", "png", opener=opener(200, b"[]"))

    def nowhere(request_, timeout=None):
        import urllib.error

        raise urllib.error.URLError(ConnectionRefusedError(10061, "refused"))

    with pytest.raises(service.Unreachable) as away:
        service.encode(CARD, opener=nowhere)
    assert away.value.reason == "service_unreachable" and away.value.answered is False, "no answer, so perhaps nothing went"


# ----------------------------------------------------------------- the reader

def test_the_reader_finds_codes_in_every_format_and_at_an_angle():
    pytest.importorskip("zxingcpp")
    Image = pytest.importorskip("PIL.Image")
    code = symbol.encode(CARD)
    base = Image.open(io.BytesIO(symbol.png(code, scale=6))).convert("L")
    for kind in ("PNG", "JPEG", "GIF", "WEBP"):
        buffer = io.BytesIO()
        base.save(buffer, format=kind)
        assert reader.read(buffer.getvalue()) == [CARD], kind
    for turned in (base.rotate(90, expand=True), base.rotate(17, expand=True, fillcolor=255), Image.eval(base, lambda v: 255 - v)):
        buffer = io.BytesIO()
        turned.save(buffer, format="PNG")
        assert reader.read(buffer.getvalue()) == [CARD], "turned, tilted and light on dark"
    two = Image.new("L", (900, 450), 255)
    two.paste(base.resize((400, 400)), (10, 10))
    other = "aamio:scope/" + OTHER
    two.paste(Image.open(io.BytesIO(symbol.png(symbol.encode(other), scale=10))).convert("L"), (470, 10))
    buffer = io.BytesIO()
    two.save(buffer, format="PNG")
    assert sorted(reader.read(buffer.getvalue())) == sorted([CARD, other])


def test_the_reader_checks_the_size_before_a_pixel_is_decoded():
    pytest.importorskip("PIL")
    import struct
    import zlib

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    huge = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 6000, 6000, 1, 0, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(b"")) + chunk(b"IEND", b"")
    with pytest.raises(reader.Unreadable) as failed:
        reader.read(huge)
    assert failed.value.reason == "too_big" and "6000 x 6000" in failed.value.fix
    with pytest.raises(reader.Unreadable) as failed:
        reader.read(b"\x89PNG\r\n\x1a\n" + b"broken" * 10)
    assert failed.value.reason == "not_readable"
    with pytest.raises(reader.Unreadable) as failed:
        reader.read(b"GIF8 not quite")
    assert failed.value.reason == "not_a_picture"


def test_a_camera_frame_is_read_from_its_grey_bytes():
    pytest.importorskip("zxingcpp")
    Image = pytest.importorskip("PIL.Image")
    frame = Image.new("L", (640, 480), 128)
    frame.paste(Image.open(io.BytesIO(symbol.png(symbol.encode(CARD), scale=5))).convert("L"), (100, 40))
    assert reader.read_frame(640, 480, frame.tobytes()) == [CARD]
    assert reader.read_frame(64, 48, bytes(64 * 48)) == []


# ------------------------------------------------------------- through the core

@pytest.fixture
def real_addon(monkeypatch):
    """QR as this tree has it, named by AAMIO_ADDONS, on the path of the processes the core starts."""
    monkeypatch.setenv("AAMIO_ADDONS", "aamio_qrcast")
    monkeypatch.setenv("PYTHONPATH", SOURCE + os.pathsep + os.environ.get("PYTHONPATH", ""))
    monkeypatch.setattr(addons, "_cache", {})
    monkeypatch.setattr(addons, "_home", None)
    monkeypatch.setattr(addon_process, "_limits", {})


def command(capsys, home, *words):
    try:
        code = cli.main(["--home", home, "--host", "https://fake.test", "--no-archive"] + list(words))
    except SystemExit as stop:
        code = stop.code
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_the_core_lists_qrcast_from_its_manifest_without_running_it(real_addon, tmp_path, capsys):
    code, out, _ = command(capsys, str(tmp_path / "home"), "addon", "list")
    row = json.loads(out)["addons"][0]
    assert code == 0 and row["name"] == "qrcast" and row["contract"] == 2 and row["version"] == ADDON_VERSION and row["named_in"] == "AAMIO_ADDONS"
    assert row["commands"] == ["card", "read", "scan", "show", "show-signed"]
    assert row["mcp_tools"] == ["aamio_addon_qrcast_show", "aamio_addon_qrcast_show_signed", "aamio_addon_qrcast_read", "aamio_addon_qrcast_scan"]
    assert row["environment"] == ["DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "XAUTHORITY"]
    tools = {tool["name"]: tool for tool in mcp_server.tools()}
    assert tools["aamio_addon_qrcast_show"]["inputSchema"]["properties"]["address"]["pattern"] == "^[a-z2-7]{20}$" and "never a key" in tools["aamio_addon_qrcast_show"]["description"]
    assert tools["aamio_addon_qrcast_scan"]["annotations"]["readOnlyHint"] is True and "never sent" in tools["aamio_addon_qrcast_scan"]["description"]


def test_a_code_written_and_read_back_through_the_core_sends_nothing(real_addon, tmp_path, capsys):
    pytest.importorskip("zxingcpp")
    pytest.importorskip("PIL")
    home = str(tmp_path / "home")
    out = tmp_path / "card.png"
    code, said, _ = command(capsys, home, "addon", "qrcast", "show", ADDRESS, "--name", "stue-tv", "--out", str(out))
    made = json.loads(said)
    assert code == 0 and made["status"] == "written" and made["engine"] == "local" and out.exists()
    code, said, _ = command(capsys, home, "addon", "qrcast", "read", str(out))
    seen = json.loads(said)
    assert code == 0 and seen["status"] == "seen" and seen["engine"] == "local" and seen["card"]["name"] == "stue-tv" and seen["card"]["expires_at"] == made["expires_at"]
    code, said, _ = command(capsys, home, "addon", "qrcast", "card", ADDRESS)
    assert code == 0 and json.loads(said)["card"].startswith("aamio:scope/%s?t=" % ADDRESS) and 3500 < json.loads(said)["expires_at"] - time.time() <= 3600
    code, said, _ = command(capsys, home, "addon", "qrcast", "show", SCOPE_KEY)
    assert code == 2 and json.loads(said)["reason"] == "a_key_not_an_address"
    code, said, _ = command(capsys, home, "addon", "qrcast", "scan", "--seconds", "99")
    assert code == 2 and json.loads(said)["reason"] == "invalid_seconds", "a length out of bounds opens no camera"
    assert not os.path.exists(os.path.join(home, "addons", "qrcast")), "no command needs the home, so none made a directory in it"


def test_over_mcp_a_key_is_refused_and_an_argument_the_schema_lacks_too(real_addon, tmp_path):
    runtime = Runtime(home=str(tmp_path / "home"), host="https://fake.test", archive=False)
    try:
        reply = mcp_server.handle(runtime, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "aamio_addon_qrcast_show", "arguments": {"address": READ_KEY}}})
        assert reply["result"]["isError"] is True and reply["result"]["structuredContent"]["reason"] == "a_key_not_an_address"
        reply = mcp_server.handle(runtime, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "aamio_addon_qrcast_read", "arguments": {"file": str(tmp_path / "missing.png")}}})
        assert reply["result"]["isError"] is True and reply["result"]["structuredContent"]["reason"] == "no_such_file"
        reply = mcp_server.handle(runtime, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "aamio_addon_qrcast_scan", "arguments": {"seconds": 5, "engine": "aisense"}}})
        assert reply["result"]["isError"] is True and reply["result"]["structuredContent"].get("given") == ["engine"], "scan has no engine: the camera is read here only"
    finally:
        runtime.close()


@pytest.mark.skipif(os.environ.get("AAMIO_LIVE") != "1", reason="calls aisenseapi.com; set AAMIO_LIVE=1")
def test_live_a_code_made_at_aisense_reads_back_here_and_there(tmp_path):
    out = tmp_path / "theirs.png"
    longest = "R" + "x" * 31
    said = process.handle(request("command", "show", address=ADDRESS, name=longest, out=str(out), engine="aisense"))
    made = said["result"]
    assert said["exit_code"] == 0 and made["status"] == "written" and made["engine"] == "aisense" and len(made["card"]) == 80, made
    for engine in ("local", "aisense"):
        said = process.handle(request("tool", "aamio_addon_qrcast_read", file=str(out), engine=engine))
        assert said["exit_code"] == 0 and said["result"]["engine"] == engine and said["result"]["card"]["name"] == longest, (engine, said)
    ours = tmp_path / "ours.png"
    process.handle(request("command", "show", address=ADDRESS, out=str(ours)))
    said = process.handle(request("tool", "aamio_addon_qrcast_read", file=str(ours), engine="aisense"))
    assert said["exit_code"] == 0 and said["result"]["engine"] == "aisense", "aisense reads the local code too"
    blank = tmp_path / "blank.png"
    blank.write_bytes(symbol.png(symbol.Symbol(1, 0, [[False] * 21 for _ in range(21)]), scale=8))
    said = process.handle(request("tool", "aamio_addon_qrcast_read", file=str(blank), engine="aisense"))
    assert said["exit_code"] == 3 and said["result"]["status"] == "nothing_seen" and said["result"]["engine"] == "aisense"


def test_an_unknown_call_is_said_as_the_other_two_editions_say_it():
    """A name as it is, and anything else as JSON, as aamio-php and the Node runtime say it."""
    tail = ". aamio addon qrcast --help lists its commands, and aamio addon list its tools."
    assert run(request("command", "nope"))["result"]["fix"] == "The add-on qrcast has no command called nope" + tail
    odd = dict(request("command", "nope"), name={"not": "a name"})
    assert run(odd)["result"]["fix"] == 'The add-on qrcast has no command called {"not":"a name"}' + tail


# ----------------------------------------------------------------- where a medium is reached

KEY = "ebVWLo_mVPlAeLES6KmLp5AfhTrmlb7X4OORC60ElmQ"
BT_HERE = "bt:00:00:5E:00:53:01"
HERE_SAID = [{"transport": "bt", "medium": "bt", "here": [BT_HERE], "at": NOW}]


def test_the_card_of_0_2_0_is_earshot_s_with_media_where_they_are_reached_and_the_key():
    made = run(request("command", "card", address=ADDRESS, via=BT_HERE + ",internet", key=KEY))["result"]
    assert made["card"] == "aamio:scope/%s?t=%d&v=%s,internet&k=%s" % (ADDRESS, NOW + 3600, BT_HERE, KEY)
    assert made["card"] == sound_card.make(ADDRESS, None, NOW + 3600, [BT_HERE, "internet"], KEY), "a card seen and a card heard are one thing"
    assert "everyone who sees the code" in made["note"] and "0.2.0" in made["note"]
    said = run(request("command", "card", address=ADDRESS, via="bt"))
    assert said["exit_code"] == 2 and said["result"]["reason"] == "key_needed"


def test_over_mcp_show_puts_the_runtime_s_key_and_where_this_machine_is_reached_on_the_card():
    def tool(**arguments):
        asked = request("tool", "aamio_addon_qrcast_show", **arguments)
        asked["own_key"], asked["here"] = KEY, HERE_SAID
        return asked
    screen = Screen()
    said = run(tool(address=ADDRESS, via=["bt"]), display=screen)
    assert said["exit_code"] == 0 and said["result"]["card"] == "aamio:scope/%s?t=%d&v=%s&k=%s" % (ADDRESS, NOW + 3600, BT_HERE, KEY)
    said = run(tool(address=ADDRESS, via=["lan"]), display=Screen())
    assert said["result"]["card"].endswith("&v=lan&k=" + KEY) and "without where you are reached on it" in said["result"]["note"]
    said = run(tool(address=ADDRESS, via=[BT_HERE]), display=Screen())
    assert said["exit_code"] == 2 and said["result"]["reason"] == "invalid_via"


def test_a_card_seen_with_where_a_medium_is_reached_says_the_bind_and_binds_nothing(tmp_path):
    text = sound_card.make(ADDRESS, "stue-tv", NOW + 3600, [BT_HERE], KEY)
    said = run(request("command", "read", file=picture(tmp_path)), local=Local([text]))
    assert said["result"]["status"] == "seen" and said["result"]["card"]["via"] == [BT_HERE]
    assert "aamio transport bind stue-tv TRANSPORT --address %s" % BT_HERE in said["result"]["bind"]


MEDIA_SAID = [{"transport": "bt", "medium": "bt"}, {"transport": "lan", "medium": "lan"}]


def test_over_mcp_the_bind_names_the_transport_of_the_first_medium_on_the_card_this_machine_has(tmp_path):
    """Nobody has to know which transport carries which medium: the core says which this machine has (media), and the
    reader names the one to bind (the review of 19 November 2026)."""
    text = sound_card.make(ADDRESS, "stue-tv", NOW + 3600, ["ble", BT_HERE], KEY)
    asked = request("tool", "aamio_addon_qrcast_read", file=picture(tmp_path))
    asked["media"] = MEDIA_SAID
    said = run(asked, local=Local([text]))
    assert said["result"]["status"] == "seen"
    assert "aamio partner add stue-tv %s, then aamio transport bind stue-tv bt --address %s sends your messages to them over bt." % (KEY, BT_HERE) in said["result"]["bind"]
    asked["media"] = [{"transport": "lan", "medium": "lan"}]
    said = run(asked, local=Local([text]))
    assert "no transport on this machine carries any of them" in said["result"]["bind"] and "aamio transport bind" not in said["result"]["bind"]
    scanned = request("tool", "aamio_addon_qrcast_scan", seconds=5)
    scanned["media"] = MEDIA_SAID
    said = run(scanned, frames=Camera([(4, 2, "card")], seen={"card": [text]}))
    assert said["result"]["status"] == "seen" and "aamio transport bind stue-tv bt --address %s" % BT_HERE in said["result"]["bind"]
    with open(os.path.join(os.path.dirname(process.__file__), "aamio-addon.json"), encoding="utf-8") as handle:
        manifest = json.load(handle)
    for name in ("aamio_addon_qrcast_read", "aamio_addon_qrcast_scan"):
        spec = next(tool for tool in manifest["tools"] if tool["name"] == name)
        assert spec.get("needs") == ["media"], "%s asks which transports this machine has, and for nothing that starts one" % name


def test_over_mcp_a_medium_whose_transport_has_no_address_goes_on_the_card_alone_and_nothing_is_wrong():
    def tool(here):
        asked = request("tool", "aamio_addon_qrcast_show", address=ADDRESS, via=["ble", "bt"])
        asked["own_key"], asked["here"] = KEY, here
        return asked
    said = run(tool([{"transport": "ble", "medium": "ble", "here": [], "at": NOW}] + HERE_SAID), display=Screen())
    assert said["exit_code"] == 0 and said["result"]["card"].endswith("&v=ble,%s&k=%s" % (BT_HERE, KEY))
    assert "The card names ble without an address, as this machine's transport over ble gives none a card can carry" in said["result"]["note"]
    assert "No enabled transport on this machine says" not in said["result"]["note"]
    said = run(tool(HERE_SAID), display=Screen())
    assert "No enabled transport on this machine says where it is reached over ble" in said["result"]["note"]


def test_a_bad_address_is_said_before_a_bad_via_as_before_0_2_0():
    for kind, call in (("command", "card"), ("tool", "aamio_addon_qrcast_show")):
        said = run(request(kind, call, address="not-an-address", via="x y", key=KEY))
        assert said["exit_code"] == 2 and said["result"]["reason"] == "not_a_write_address", (kind, said)


# ----------------------------------------------------------------- signed cards

with open(os.path.join(HERE, "card_vectors.json"), encoding="utf-8") as handle:
    PROOFS = json.load(handle)["proof"]
SIGNED = next(case for case in PROOFS["cases"] if case["id"] == "valid")
WRONG = next(case for case in PROOFS["cases"] if case["id"] == "wrong_signer")["proof"]
SIGNER = PROOFS["public_key"]


def signed_request(kind, own_key=SIGNER, **arguments):
    asked = request(kind, "show-signed" if kind == "command" else "aamio_addon_qrcast_show_signed", **arguments)
    asked["own_key"] = own_key if kind == "tool" else None
    return asked


class Ticking:
    """A clock that moves on by step at each look, as a camera's frames come."""

    def __init__(self, start, step):
        self.now = start
        self.step = step

    def __call__(self):
        self.now += self.step
        return self.now


def test_a_signed_card_is_drawn_here_as_two_codes_side_by_side_and_read_back_as_signed(tmp_path):
    pytest.importorskip("zxingcpp")
    pytest.importorskip("PIL")
    out = tmp_path / "signed.png"
    said = run(signed_request("command", card=SIGNED["card"], proof=SIGNED["proof"], out=str(out)))
    result = said["result"]
    assert said["exit_code"] == 0 and result["status"] == "written" and result["engine"] == "local"
    assert result["card"] == SIGNED["card"] and result["proof"] == SIGNED["proof"] and result["signed_by"] == SIGNER
    assert result["code"]["modules"] and result["code"]["proof_modules"] and "the one on the right its signature" in result["note"]
    assert sorted(reader.read(out.read_bytes())) == sorted([SIGNED["card"], SIGNED["proof"]]), "two codes, each read as it is"
    seen = run(request("command", "read", file=str(out)), local=reader.read)["result"]
    assert seen["status"] == "seen" and seen["signature"] == "verified" and seen["signed_by"] == SIGNER
    assert "signed by the key it carries" in seen["bind"] and "does not say whose key it is" in seen["bind"]
    for ending in ("svg", "txt"):
        written = run(signed_request("command", card=SIGNED["card"], proof=SIGNED["proof"], out=str(tmp_path / ("signed." + ending))))
        assert written["exit_code"] == 0 and written["result"]["format"] == ("svg" if ending == "svg" else "text")


def test_over_mcp_only_this_runtimes_own_signed_card_is_shown():
    screen_ = Screen()
    said = run(signed_request("tool", card=SIGNED["card"], proof=SIGNED["proof"]), display=screen_)
    assert said["exit_code"] == 0 and said["result"]["status"] == "shown" and len(screen_.shown) == 1
    said = run(signed_request("tool", own_key=KEY, card=SIGNED["card"], proof=SIGNED["proof"]))
    assert said["exit_code"] == 2 and said["result"]["reason"] == "not_this_runtimes_card"


@pytest.mark.parametrize("arguments, reason", [
    ({"proof": SIGNED["proof"]}, "no_card"),
    ({"card": SIGNED["card"]}, "no_proof"),
    ({"card": SIGNED["card"], "proof": WRONG}, "invalid_proof"),
    ({"card": SIGNED["card"], "proof": SIGNED["proof"] + "\n"}, "invalid_proof"),
    ({"card": SIGNED["card"] + "\n", "proof": SIGNED["proof"]}, "invalid_card"),
    ({"card": "aamio:scope/" + ADDRESS, "proof": SIGNED["proof"]}, "invalid_proof"),
], ids=["no card", "no proof", "another key's", "a line ending", "a changed card", "a card without a key"])
def test_a_signed_card_is_shown_only_whole_and_fitting(arguments, reason):
    screen_ = Screen()
    said = run(signed_request("command", **arguments), display=screen_)
    assert said["exit_code"] == 2 and said["result"]["reason"] == reason and screen_.shown == []


def test_a_signed_card_past_its_end_is_not_shown():
    said = run(signed_request("command", card=SIGNED["card"], proof=SIGNED["proof"]), now=2000000000)
    assert said["exit_code"] == 2 and said["result"]["reason"] == "card_expired"


def test_what_a_proof_seen_says_of_the_card(tmp_path):
    path = picture(tmp_path)

    def read(texts):
        return run(request("command", "read", file=path), local=Local(texts))

    assert read([SIGNED["card"], SIGNED["proof"]])["result"]["signature"] == "verified"
    assert read([SIGNED["proof"], SIGNED["card"]])["result"]["signature"] == "verified", "in either order"
    lone = read([SIGNED["card"]])["result"]
    assert lone["signature"] == "unverified" and "signed_by" not in lone and "no signature was seen with it" in lone["bind"]
    bad = read([SIGNED["card"], WRONG])["result"]
    assert bad["signature"] == "invalid_proof" and "does not fit it" in bad["bind"] and "does not fit it" in bad["note"]
    plain = read([CARD])["result"]
    assert plain["signature"] == "unverified" and "bind" not in plain, "a card without a key reads as before"
    two = read([SIGNED["card"], "aamio:scope/%s?n=kjokken" % OTHER, WRONG])["result"]
    assert two["signature"] == "unverified", "with two cards seen, a proof that fits neither is not pinned on the first"
    turned = next(case for case in PROOFS["cases"] if case["id"] == "signed_nonstandard_field_order")
    same = read([SIGNED["card"], turned["card"], turned["proof"]])["result"]
    assert same["signature"] == "verified" and "also_seen" not in same, "one card written two ways: the proof fits the bytes it was made for"
    alone = read([SIGNED["proof"]])
    assert alone["exit_code"] == 3 and alone["result"]["reason"] == "signature_without_card"


def scan_with(frames, clock):
    return process.handle(request("command", "scan", seconds="20"), read_local=Local(), display=Screen(), frames=frames, read_frame=frames.read, clock=clock)


def test_scan_looks_a_moment_longer_for_the_proof_of_a_card_with_a_key():
    frames = Camera([(640, 480, "card")] * 2 + [(640, 480, "both"), (640, 480, "never")], seen={"card": [SIGNED["card"]], "both": [SIGNED["card"], SIGNED["proof"]]})
    said = scan_with(frames, Ticking(NOW, 0.25))
    assert said["result"]["signature"] == "verified" and said["result"]["frames"] == 3 and frames.closed is True
    frames = Camera([(640, 480, "card")] * 40, seen={"card": [SIGNED["card"]]})
    said = scan_with(frames, Ticking(NOW, 0.25))
    assert said["exit_code"] == 0 and said["result"]["signature"] == "unverified" and said["result"]["frames"] < 10, "%d frames" % said["result"]["frames"]
    frames = Camera([(640, 480, "proof"), (640, 480, "card")], seen={"proof": [SIGNED["proof"]], "card": [SIGNED["card"]]})
    said = scan_with(frames, Ticking(NOW, 0.25))
    assert said["result"]["signature"] == "verified" and said["result"]["frames"] == 2, "a proof seen before its card counts"
    frames = Camera([(640, 480, "plain"), (640, 480, "never")], seen={"plain": [CARD]})
    assert scan_with(frames, Ticking(NOW, 0.25))["result"]["frames"] == 1, "a card without a key is said at once, as before"


def knocking(asked, contact=1):
    """The request as a core that knocks on a signed card sends it: it says so itself, in what it says of aamio."""
    asked["aamio"] = dict(asked["aamio"], contact=contact)
    return asked


def test_a_signed_card_seen_says_how_to_knock_to_a_core_that_knocks(tmp_path):
    path = picture(tmp_path)

    def read(texts, kind="command", contact=1):
        asked = request(kind, "read" if kind == "command" else "aamio_addon_qrcast_read", file=path)
        return run(asked if contact is None else knocking(asked, contact), local=Local(texts))["result"]

    signed = read([SIGNED["card"], SIGNED["proof"]])
    assert signed["signature"] == "verified" and signed["signed"] == {"card": SIGNED["card"], "proof": SIGNED["proof"]}
    assert signed["knock"].startswith('aamio poke send --card "%s" --proof %s knocks on whoever made the card' % (SIGNED["card"], SIGNED["proof"]))
    assert "a contact for up to an hour, and no partner" in signed["knock"] and "aamio poke pair ID" in signed["knock"]
    assert signed["knock"].endswith("on the two machines, and binds lan when both machines have a transport for it.")
    assert list(signed).index("knock") < list(signed).index("bind"), "the knock is said before the way by hand"
    assert "aamio partner add field %s" % SIGNER in signed["bind"], "and by hand as before"
    over_mcp = read([SIGNED["card"], SIGNED["proof"]], kind="tool")
    assert over_mcp["knock"].startswith("aamio_poke_send with the card and the proof in signed knocks on whoever made the card")
    assert "aamio_poke_pair" in over_mcp["knock"] and "--card" not in over_mcp["knock"]
    assert over_mcp["knock"].endswith("which each of them says in a form, and binds lan when both machines have a transport for it.")
    older = read([SIGNED["card"], SIGNED["proof"]], contact=None)
    assert "knock" not in older and older["signed"] == signed["signed"] and older["bind"] == signed["bind"], "a core that says nothing of it is told of no knock"
    for said in (0, -1, 1.5, True, "1", None, [1], float("inf")):
        assert "knock" not in read([SIGNED["card"], SIGNED["proof"]], contact=said), "contact %r is no core that knocks" % (said,)
    assert "knock" in read([SIGNED["card"], SIGNED["proof"]], contact=2), "a later model of first contact knocks too"
    assert "knock" in read([SIGNED["card"], SIGNED["proof"]], contact=1.0), "1.0 is the number 1"
    asked = request("command", "read", file=path)
    asked["aamio"] = "0.7.10"
    assert "knock" not in run(asked, local=Local([SIGNED["card"], SIGNED["proof"]]))["result"], "what a core says of itself is an object, or it has said nothing"

    turned = next(case for case in PROOFS["cases"] if case["id"] == "signed_nonstandard_field_order")
    both = read([SIGNED["card"], turned["card"], turned["proof"]])
    assert both["signed"] == {"card": turned["card"], "proof": turned["proof"]}, "of one card written two ways, the one the proof was made for is the one knocked on"
    assert both["knock"].startswith('aamio poke send --card "%s" --proof %s ' % (turned["card"], turned["proof"]))

    bare = next(case for case in PROOFS["cases"] if case["id"] == "valid_without_expiry")
    plain_signed = read([bare["card"], bare["proof"]])
    assert plain_signed["signed"] == {"card": bare["card"], "proof": bare["proof"]}
    assert plain_signed["knock"].endswith("find the same six digits on the two machines."), "a card that names no medium has none to bind"

    alone = read([SIGNED["card"]])
    assert "signed" not in alone and alone["knock"].startswith("aamio poke send --card knocks on a signed card only, and this one was seen without its signature.")
    assert "aamio scope add field --address %s, then aamio poke send --door field" % ADDRESS in alone["knock"]
    bad = read([SIGNED["card"], WRONG])
    assert "signed" not in bad and "and this one came with a signature that does not fit it." in bad["knock"]
    tool_alone = read([SIGNED["card"]], kind="tool")
    assert tool_alone["knock"].startswith("aamio_poke_send takes a signed card only, as card and proof, and this one was seen without its signature.")
    assert "aamio_scope_add with name field and address %s, then aamio_poke_send with door field" % ADDRESS in tool_alone["knock"]
    assert "knock" not in read([CARD]), "a card without a key has nobody to knock on"


def test_scan_tells_a_core_that_knocks_of_the_knock_too():
    def scanned(asked):
        frames = Camera([(640, 480, "both")], seen={"both": [SIGNED["card"], SIGNED["proof"]]})
        return process.handle(asked, read_local=Local(), display=Screen(), frames=frames, read_frame=frames.read, clock=Ticking(NOW, 0.25))["result"]

    said = scanned(knocking(request("command", "scan", seconds="20")))
    assert said["status"] == "seen" and said["signature"] == "verified" and said["knock"].startswith("aamio poke send --card")
    said = scanned(request("command", "scan", seconds="20"))
    assert said["signature"] == "verified" and "knock" not in said


def test_a_card_signed_by_the_core_shows_and_reads_back_through_the_core(real_addon, tmp_path, capsys):
    pytest.importorskip("zxingcpp")
    pytest.importorskip("PIL")
    home = str(tmp_path / "home")
    code, said, _ = command(capsys, home, "scope", "new", "stue")
    assert code in (0, None)
    code, said, _ = command(capsys, home, "scope", "card", "stue", "--name", "stue-tv")
    signed = json.loads(said)
    out = tmp_path / "signed.png"
    code, said, _ = command(capsys, home, "addon", "qrcast", "show-signed", signed["card"], signed["proof"], "--out", str(out))
    assert code == 0 and json.loads(said)["status"] == "written"
    code, said, _ = command(capsys, home, "addon", "qrcast", "read", str(out))
    seen = json.loads(said)
    assert code == 0 and seen["signature"] == "verified" and seen["signed_by"] == signed["key"] and seen["card"]["name"] == "stue-tv"

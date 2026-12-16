"""Sealed envelopes as files: aamio carry export, import, allow, revoke and list (16 December 2026).

Field round 3 could not try aamio-relay: the relay takes and hands on finished, sealed envelopes as files, and no released
core made such a file from a home or took one into another. A message goes as a file in a session of its own without a
challenge (contract 3, A6.4): one message, one deadline, so the files stand alone and their order does not matter. A
home takes a message only from a partner it allowed and names with --from, only sealed, and only while it trusts its
clock. The receipt comes back the same way and confirms the message; a receipt needs only --from, since it can do
nothing but confirm a message exported from that home.
"""

import contextlib
import io
import json
import os
import time

import pytest

from aamio import carry, carry_state, cli
from aamio.carrier import Carrier
from aamio.carry_state import CarryState
from aamio.crypto import Keys, unb64url
from aamio.runtime import Runtime

ONE_WAY = carry_state.profile(challenge=False, accept_unchallenged=True)


@pytest.fixture(autouse=True)
def nowhere(monkeypatch):
    monkeypatch.setenv("AAMIO_BOARD", "http://127.0.0.1:9")
    monkeypatch.delenv("AAMIO_ADDONS", raising=False)


def run(home, *words):
    """One command, as aamio on the command line runs it: (exit code, its answer read as JSON when it is, standard error)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(["--home", str(home), "--host", "http://127.0.0.1:9"] + [str(word) for word in words])
    try:
        said = json.loads(out.getvalue())
    except ValueError:
        said = out.getvalue()
    return code, said, err.getvalue()


def ok(home, *words):
    code, said, err = run(home, *words)
    assert code == 0, (said, err)
    return said


def homes(tmp_path):
    """Two homes, ada and bob, each the other's partner."""
    a, b = tmp_path / "a", tmp_path / "b"
    ka, kb = ok(a, "whoami")["key"], ok(b, "whoami")["key"]
    ok(a, "partner", "add", "bob", kb)
    ok(b, "partner", "add", "ada", ka)
    return a, b, ka, kb


def folder(tmp_path, name):
    path = tmp_path / name
    path.mkdir(exist_ok=True)
    return path


def read_carried(home):
    """What aamio read hands over that came as a file. Only with something there: with nothing, read says the inbox at the
    service could not be opened, as it does wherever nothing came over a transport."""
    return [entry for entry in ok(home, "read")["messages"] if entry["channel"] == "carry"]


def carried(home):
    """What came as a file and waits to be read, without handing it over and without the service."""
    runtime = Runtime(home=str(home), host="http://127.0.0.1:9", archive=False)
    try:
        service = runtime.transport_service()
        return service.entries() if service.has_pending() else []
    finally:
        runtime.release()


def test_a_message_goes_as_a_file_and_its_receipt_confirms_it(tmp_path):
    a, b, ka, kb = homes(tmp_path)
    relay, back = folder(tmp_path, "relay"), folder(tmp_path, "back")
    sent = ok(a, "carry", "export", "bob", "the gate code is 4711", "--out", relay / "m1.amc")
    assert sent["status"] == "waiting" and sent["via"] == "carry" and sent["to"] == "bob"
    assert 86_400 - 5 <= sent["deadline"] - int(time.time()) <= 86_400, "a day when nothing else is said"
    raw = (relay / "m1.amc").read_bytes()
    assert raw[:5] == carry.MAGIC + bytes([carry.SEALED]) and raw[5:9] == carry.hint(unb64url(kb)), "sealed to bob, as the relay takes it"
    assert [row["status"] for row in ok(a, "carry", "list")["exported"]] == ["waiting"]

    ok(b, "carry", "allow", "ada")
    taken = ok(b, "carry", "import", relay / "m1.amc", "--from", "ada", "--receipts", back)
    assert taken["taken"] == 1 and taken["refused"] == 0
    row = taken["files"][0]
    assert row["status"] == "accepted" and row["from"] == "ada" and row["sha256"] == sent["sha256"]
    assert os.path.dirname(row["receipt"]) == str(back) and os.path.exists(row["receipt"])

    got = read_carried(b)
    assert len(got) == 1 and got[0]["body"]["text"] == "the gate code is 4711"
    assert got[0]["verified"] is True and got[0]["encrypted"] is True and got[0]["sender"] == "ada" and got[0]["via"] == "carry"
    assert got[0]["sha256"] == sent["sha256"], "read names it by the hash the sender has"

    # bob is not allowed at ada's: a receipt needs only --from, since it can only confirm a message exported from here.
    confirmed = ok(a, "carry", "import", row["receipt"], "--from", "bob", "--receipts", folder(tmp_path, "unused"))
    assert confirmed["files"][0]["status"] == "confirmed" and confirmed["files"][0]["mark"] == sent["mark"]
    assert [row["status"] for row in ok(a, "carry", "list")["exported"]] == ["confirmed"]
    assert os.listdir(tmp_path / "unused") == [], "a receipt taken in writes no receipt of its own"


def test_nothing_is_taken_from_a_partner_not_allowed_and_revoke_stops_it_again(tmp_path):
    a, b, _ka, _kb = homes(tmp_path)
    relay, back = folder(tmp_path, "relay"), folder(tmp_path, "back")
    ok(a, "carry", "export", "bob", "first", "--out", relay / "1.amc")

    code, said, _ = run(b, "carry", "import", relay / "1.amc", "--from", "ada", "--receipts", back)
    assert code == 1 and said["refused"] == 1
    assert said["files"][0]["error_code"] == "carry_sender_not_allowed" and "aamio carry allow ada" in said["files"][0]["error"]
    assert carried(b) == [] and os.listdir(back) == [], "refused, nothing kept and no receipt"

    assert ok(b, "carry", "allow", "ada")["already"] is False
    assert ok(b, "carry", "allow", "ada")["already"] is True
    assert [row["partner"] for row in ok(b, "carry", "list")["allowed"]] == ["ada"]
    assert ok(b, "carry", "import", relay / "1.amc", "--from", "ada", "--receipts", back)["files"][0]["status"] == "accepted"

    assert ok(b, "carry", "revoke", "ada")["was_allowed"] is True
    ok(a, "carry", "export", "bob", "second", "--out", relay / "2.amc")
    code, said, _ = run(b, "carry", "import", relay / "2.amc", "--from", "ada", "--receipts", back)
    assert code == 1 and said["files"][0]["error_code"] == "carry_sender_not_allowed"
    assert ok(b, "carry", "list")["allowed"] == []


def test_an_allowance_that_cannot_be_read_takes_nothing(tmp_path):
    a, b, _ka, _kb = homes(tmp_path)
    relay, back = folder(tmp_path, "relay"), folder(tmp_path, "back")
    ok(b, "carry", "allow", "ada")
    ok(a, "carry", "export", "bob", "hi", "--out", relay / "1.amc")
    (b / "transports" / "carry-allowed.json").write_bytes(b"{half")
    code, said, _ = run(b, "carry", "import", relay / "1.amc", "--from", "ada", "--receipts", back)
    assert code == 1 and said["error_code"] == "carry_allowed_unreadable"
    assert carried(b) == [] and os.listdir(back) == []
    code, said, _ = run(b, "carry", "allow", "ada")
    assert code == 1 and said["error_code"] == "carry_allowed_unreadable", "and nothing is written over what could not be read"
    assert (b / "transports" / "carry-allowed.json").read_bytes() == b"{half"


def test_a_message_from_someone_not_named_with_from_is_refused(tmp_path):
    a, b, _ka, _kb = homes(tmp_path)
    cid = Keys.generate()
    ok(b, "partner", "add", "cid", cid.public)
    ok(b, "carry", "allow", "ada")
    ok(b, "carry", "allow", "cid")
    relay, back = folder(tmp_path, "relay"), folder(tmp_path, "back")
    ok(a, "carry", "export", "bob", "from ada", "--out", relay / "1.amc")

    code, said, _ = run(b, "carry", "import", relay / "1.amc", "--from", "cid", "--receipts", back)
    assert code == 1 and said["files"][0]["error_code"] == "carry_unknown_sender"
    assert carried(b) == []

    code, said, _ = run(b, "carry", "import", relay / "1.amc", "--from", "nobody", "--receipts", back)
    assert code == 1 and said["error_code"] == "unknown_partner"


def test_a_copy_and_the_same_bytes_written_again_are_duplicates_with_the_same_receipt(tmp_path):
    a, b, _ka, _kb = homes(tmp_path)
    relay, back = folder(tmp_path, "relay"), folder(tmp_path, "back")
    ok(b, "carry", "allow", "ada")
    sent = ok(a, "carry", "export", "bob", "once", "--out", relay / "1.amc")
    again = ok(a, "carry", "export", "--again", sent["mark"], "--out", relay / "1-again.amc")
    assert again["again"] is True and again["sha256"] == sent["sha256"]
    assert (relay / "1.amc").read_bytes() == (relay / "1-again.amc").read_bytes()

    taken = ok(b, "carry", "import", relay / "1.amc", relay / "1-again.amc", "--from", "ada", "--receipts", back)
    assert [row["status"] for row in taken["files"]] == ["accepted", "duplicate"]
    assert taken["files"][0]["receipt"] == taken["files"][1]["receipt"] and len(os.listdir(back)) == 1
    assert len(carried(b)) == 1, "one message, taken once"

    ok(a, "carry", "import", taken["files"][0]["receipt"], "--from", "bob", "--receipts", folder(tmp_path, "unused"))
    code, said, _ = run(a, "carry", "export", "--again", sent["mark"], "--out", relay / "1-third.amc")
    assert code == 1 and said["error_code"] == "carry_not_waiting" and not (relay / "1-third.amc").exists()
    code, said, _ = run(a, "carry", "export", "--again", "00:00:1", "--out", relay / "x.amc")
    assert code == 1 and said["error_code"] == "carry_mark_unknown"


def test_a_file_is_never_written_over_and_nothing_is_kept_for_one_not_written(tmp_path):
    a, _b, _ka, _kb = homes(tmp_path)
    relay = folder(tmp_path, "relay")
    (relay / "taken.amc").write_bytes(b"somebody's file")
    code, said, _ = run(a, "carry", "export", "bob", "hi", "--out", relay / "taken.amc")
    assert code == 1 and said["error_code"] == "carry_file_exists"
    assert (relay / "taken.amc").read_bytes() == b"somebody's file"
    code, said, _ = run(a, "carry", "export", "bob", "hi", "--out", tmp_path / "no-such-folder" / "m.amc")
    assert code == 1 and said["error_code"] == "carry_file_folder"
    assert ok(a, "carry", "list")["exported"] == [], "refused before anything was sealed or kept"
    assert [name for name in os.listdir(relay) if name.endswith(".part")] == []


def test_a_home_that_does_not_trust_its_clock_exports_nothing(tmp_path):
    a, _b, _ka, _kb = homes(tmp_path)
    ok(a, "poke", "clock", "untrusted")
    code, said, _ = run(a, "carry", "export", "bob", "when?", "--out", folder(tmp_path, "relay") / "1.amc")
    assert code == 1 and said["error_code"] == "carry_clock_untrusted" and "aamio poke clock trusted" in said["error"]
    assert ok(a, "carry", "list")["exported"] == [] and os.listdir(tmp_path / "relay") == []


def test_a_receipt_that_cannot_be_written_is_said_and_written_at_the_next_import(tmp_path, monkeypatch):
    a, b, _ka, _kb = homes(tmp_path)
    relay, back = folder(tmp_path, "relay"), folder(tmp_path, "back")
    ok(b, "carry", "allow", "ada")
    ok(a, "carry", "export", "bob", "first", "--out", relay / "1.amc")
    ok(a, "carry", "export", "bob", "second", "--out", relay / "2.amc")
    from aamio import carry_files

    publish = carry_files._publish

    def full(raw, target):
        if os.path.dirname(str(target)) == str(back):
            raise OSError(28, "No space left on device")
        return publish(raw, target)

    monkeypatch.setattr(carry_files, "_publish", full)
    code, said, _ = run(b, "carry", "import", relay / "1.amc", relay / "2.amc", "--from", "ada", "--receipts", back)
    assert code == 1 and said["receipts_not_written"] == 2 and said["refused"] == 0
    assert [row["status"] for row in said["files"]] == ["accepted", "accepted"], "both taken in, and the second one too"
    assert all(row["receipt"] is None and "Import the same file again" in row["receipt_error"] for row in said["files"])
    monkeypatch.setattr(carry_files, "_publish", publish)
    again = ok(b, "carry", "import", relay / "1.amc", relay / "2.amc", "--from", "ada", "--receipts", back)
    assert [row["status"] for row in again["files"]] == ["duplicate", "duplicate"] and len(os.listdir(back)) == 2


def test_a_home_that_does_not_trust_its_clock_takes_no_message(tmp_path):
    a, b, _ka, _kb = homes(tmp_path)
    relay, back = folder(tmp_path, "relay"), folder(tmp_path, "back")
    ok(b, "carry", "allow", "ada")
    ok(a, "carry", "export", "bob", "fresh?", "--out", relay / "1.amc")
    ok(b, "poke", "clock", "untrusted")
    code, said, _ = run(b, "carry", "import", relay / "1.amc", "--from", "ada", "--receipts", back)
    assert code == 1 and said["files"][0]["error_code"] == "carry_freshness_unknown"
    assert "aamio poke clock trusted" in said["files"][0]["error"]
    ok(b, "poke", "clock", "trusted")
    assert ok(b, "carry", "import", relay / "1.amc", "--from", "ada", "--receipts", back)["files"][0]["status"] == "accepted"


def test_what_cannot_travel_as_a_file_is_refused_and_changes_nothing(tmp_path):
    _a, b, _ka, kb = homes(tmp_path)
    bob = unb64url(kb)
    cid = Keys.generate()
    ok(b, "partner", "add", "cid", cid.public)
    ok(b, "carry", "allow", "cid")
    relay, back = folder(tmp_path, "relay"), folder(tmp_path, "back")
    now = int(time.time())

    def one_way(deadline, profile=ONE_WAY):
        state = CarryState(cid)
        return state.send(bob, state.one_way(bob, deadline), b'{"text":"x"}', profile)

    session = os.urandom(8)
    files = {
        "carry_deadline_passed": one_way(now - 3600),
        "carry_deadline_too_far": one_way(now + 8 * 86_400),
        "carry_file_readable": one_way(now + 3600, carry_state.profile(mode="readable", challenge=False, accept_unchallenged=True)),
        "carry_file_kind": CarryState(cid).ask(bob, carry_state.profile(), 0)[1],
        "carry_file_bound": carry.write(cid, bob, carry.SEALED, carry.MESSAGE, carry.BOUND, session, 1, 0, b"x", binding=os.urandom(16)),
        "carry_receipt_unknown": carry.write(cid, bob, carry.SEALED, carry.RECEIPT, 0, session, 0, 0,
                                             carry.receipt_body(carry.STORED, session, 1, b"never sent")),
        "carry_bad_magic": b"not an envelope at all",
    }
    # Sealed to another key: the relay's lane was the wrong one.
    other, stray = Keys.generate(), CarryState(cid)
    files["carry_not_for_me"] = stray.send(other.public_raw, stray.one_way(other.public_raw, now + 3600), b"x", ONE_WAY)
    paths = []
    for code, raw in files.items():
        path = relay / (code + ".amc")
        path.write_bytes(raw)
        paths.append(path)

    exit_code, said, _ = run(b, "carry", "import", *paths, "--from", "cid", "--receipts", back)
    assert exit_code == 1 and said["taken"] == 0 and said["refused"] == len(files)
    assert [row["error_code"] for row in said["files"]] == list(files)
    assert carried(b) == [] and os.listdir(back) == [], "nothing kept, no receipt, and no challenge given for the ask"


def test_twenty_files_in_one_import_in_the_opposite_order(tmp_path):
    a, b, _ka, _kb = homes(tmp_path)
    relay, back = folder(tmp_path, "relay"), folder(tmp_path, "back")
    ok(b, "carry", "allow", "ada")
    from aamio import carry_files

    runtime = Runtime(home=str(a), host="http://127.0.0.1:9", archive=False)
    try:
        marks = [carry_files.export(runtime, "bob", "number %d" % n, str(relay / ("%02d.amc" % n)))["mark"] for n in range(1, 21)]
    finally:
        runtime.release()
    paths = sorted(relay.iterdir(), reverse=True)
    taken = ok(b, "carry", "import", *paths, "--from", "ada", "--receipts", back)
    assert taken["taken"] == 20 and {row["status"] for row in taken["files"]} == {"accepted"}
    assert sorted(entry["body"]["text"] for entry in carried(b)) == sorted("number %d" % n for n in range(1, 21))
    confirmed = ok(a, "carry", "import", *sorted(back.iterdir()), "--from", "bob", "--receipts", folder(tmp_path, "unused"))
    assert sorted(row["mark"] for row in confirmed["files"]) == sorted(marks) and {row["status"] for row in confirmed["files"]} == {"confirmed"}


def test_a_carrier_never_takes_up_a_message_exported_as_a_file():
    """Taken up by the carrier of a transport the partner is bound to as well, an exported message went over it too, where the
    partner's profile has a challenge: refused, and its receipt of kind 4 ended the message as unknown while the file was
    on its way."""
    ada, bob = Keys.generate(), Keys.generate()
    sender, receiver, profile = CarryState(ada), CarryState(bob), carry_state.profile()
    session, ask = sender.ask(bob.public_raw, profile, 0)
    _, challenge, _ = receiver.deliver(ask, [ada.public_raw], profile, 0, int(time.time()))
    _, opened, _ = sender.deliver(challenge, [bob.public_raw], profile, 0, int(time.time()))
    receiver.deliver(opened, [ada.public_raw], profile, 0, int(time.time()))
    sender.send(bob.public_raw, session, b"over the transport", profile)
    over = carry_state.mark(bob.public_raw, session, 1)
    filed = sender.one_way(bob.public_raw, int(time.time()) + 3600)
    sender.send(bob.public_raw, filed, b"as a file", ONE_WAY, most=1)
    assert sender.one_way_deadline(carry_state.mark(bob.public_raw, filed, 1)) is not None and sender.one_way_deadline(over) is None

    class Medium:
        name = "stub"
        properties = {"max_frame_up": 4096, "max_frame_down": 4096}

        def poll(self, timeout=0.0):
            return []

    carrier = Carrier(sender, Medium(), profile, [bob.public_raw])
    assert list(carrier.messages) == [over], "the message over the transport is taken up, the file's is not"


def test_a_carrier_state_that_cannot_be_written_takes_and_exports_nothing(tmp_path, monkeypatch):
    """A message whose taking in was not kept gets no receipt, and the next file in the same import is refused too: the
    state in memory may hold what the file does not. A new import takes both. An export whose state was not kept writes
    no file."""
    a, b, _ka, _kb = homes(tmp_path)
    relay, back = folder(tmp_path, "relay"), folder(tmp_path, "back")
    ok(b, "carry", "allow", "ada")
    ok(a, "carry", "export", "bob", "first", "--out", relay / "1.amc")
    ok(a, "carry", "export", "bob", "second", "--out", relay / "2.amc")
    from aamio import storage

    replace = storage.replace

    def full(source, target, tries=None):
        if os.path.basename(target) == "carry.json":
            raise OSError(28, "No space left on device")
        return replace(source, target, tries)

    monkeypatch.setattr(storage, "replace", full)
    code, said, _ = run(b, "carry", "import", relay / "1.amc", relay / "2.amc", "--from", "ada", "--receipts", back)
    assert code == 1 and said["refused"] == 2 and {row["error_code"] for row in said["files"]} == {"carry_storage_failed"}
    assert os.listdir(back) == [], "no receipt for a message that was not kept"
    code, said, _ = run(a, "carry", "export", "bob", "third", "--out", relay / "3.amc")
    assert code == 1 and said["error_code"] == "carry_storage_failed" and not (relay / "3.amc").exists()
    monkeypatch.setattr(storage, "replace", replace)
    again = ok(b, "carry", "import", relay / "1.amc", relay / "2.amc", "--from", "ada", "--receipts", back)
    assert [row["status"] for row in again["files"]] == ["accepted", "accepted"] and len(os.listdir(back)) == 2
    assert [row["status"] for row in ok(a, "carry", "list")["exported"]] == ["waiting", "waiting"]


def test_a_file_not_written_keeps_its_message_for_again(tmp_path, monkeypatch):
    a, _b, _ka, _kb = homes(tmp_path)
    relay = folder(tmp_path, "relay")
    from aamio import carry_files

    publish = carry_files._publish

    def gone(raw, target):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(carry_files, "_publish", gone)
    code, said, _ = run(a, "carry", "export", "bob", "kept", "--out", relay / "1.amc")
    assert code == 1 and said["error_code"] == "carry_file_not_written" and "aamio carry export --again" in said["error"]
    mark = said["error"].split("kept as ")[1].split(" until")[0]
    monkeypatch.setattr(carry_files, "_publish", publish)
    again = ok(a, "carry", "export", "--again", mark, "--out", relay / "1.amc")
    assert again["mark"] == mark and (relay / "1.amc").exists()
    assert [row["status"] for row in ok(a, "carry", "list")["exported"]] == ["waiting"]


def test_a_folder_without_hard_links_gets_a_rename_and_still_no_file_written_over(tmp_path, monkeypatch):
    """A FAT memory stick holds no hard links: the file is renamed into place, after a last look that nothing is there."""
    from aamio import carry_files, storage

    monkeypatch.setattr(storage, "is_windows", lambda: False)

    def no_links(source, target):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "link", no_links)
    carry_files._publish(b"one", str(tmp_path / "x.amc"))
    assert (tmp_path / "x.amc").read_bytes() == b"one"
    with pytest.raises(carry_files.CodedValueError) as caught:
        carry_files._publish(b"two", str(tmp_path / "x.amc"))
    assert caught.value.error_code == "carry_file_exists" and (tmp_path / "x.amc").read_bytes() == b"one"
    assert [name for name in os.listdir(tmp_path) if name.endswith(".part")] == []


def test_on_windows_a_name_a_sync_client_holds_for_a_moment_is_tried_again(tmp_path, monkeypatch):
    from aamio import carry_files, storage

    monkeypatch.setattr(storage, "is_windows", lambda: True)
    monkeypatch.setattr(storage, "REPLACE_PAUSE", 0)
    rename, tries = os.rename, []

    def held(source, target):
        tries.append(target)
        if len(tries) < 3:
            raise PermissionError(13, "held by another program")
        return rename(source, target)

    monkeypatch.setattr(os, "rename", held)
    carry_files._publish(b"one", str(tmp_path / "x.amc"))
    assert len(tries) == 3 and (tmp_path / "x.amc").read_bytes() == b"one"


def test_transport_list_leaves_out_what_went_as_a_file(tmp_path):
    a, _b, _ka, _kb = homes(tmp_path)
    ok(a, "carry", "export", "bob", "hi", "--out", folder(tmp_path, "relay") / "1.amc")
    assert ok(a, "transport", "list")["outbox"] == []


def test_a_home_another_aamio_holds_is_said(tmp_path):
    a, _b, _ka, _kb = homes(tmp_path)
    holder = Runtime(home=str(a), host="http://127.0.0.1:9", archive=False)
    try:
        code, _said, err = run(a, "carry", "list")
    finally:
        holder.release()
    assert code == 1 and "is already using" in err


@pytest.mark.parametrize("words", [
    ["carry", "export", "bob", "--out", "m.amc"],
    ["carry", "export", "--again", "m", "bob", "hi", "--out", "m.amc"],
    ["carry", "export", "--again", "m", "--valid", "700", "--out", "m.amc"],
    ["carry", "export", "bob", "hi", "--out", "m.amc", "--valid", "599"],
    ["carry", "export", "bob", "hi", "--out", "m.amc", "--valid", "518401"],
    ["carry", "export", "bob", "hi", "--out", "m.amc", "--data", "{not json"],
    ["carry", "export", "bob", "hi", "--out", "m.amc", "--re", "short"],
])
def test_what_the_command_line_alone_shows_is_wrong_is_refused_before_the_home(tmp_path, words):
    home = tmp_path / "home"
    code, said, err = run(home, *words)
    assert code in (1, 2) and not home.exists(), (code, said, err)
    if code == 1:
        assert said["error_code"] == "invalid_re"

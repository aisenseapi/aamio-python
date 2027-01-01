"""The add-on aamio-files in addons/files: its check and its own tests, run against the core in this tree.

aamio-files is a separate distribution installed with pip. It pins one
version of the core and uses parts of the runtime that are
not promised outside it, so a change here can break it with no other test
noticing. Its own tests run as its README runs them, with the add-on as
pip install -e leaves it and this core from src, never installed copies of
either, which could be other versions. Its round trip needs aamio-js beside
this repository with its Node dependencies installed, or AAMIO_JS_CHECKOUT
naming such a copy, and node on the path; without them it is skipped, as the
other cross-runtime tests are.
"""

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ADDON = os.path.join(HERE, "..", "addons", "files")
CORE = os.path.join(HERE, "..", "src")
SIM = os.path.join(HERE, "..", "addons", "sim-radio", "src")
JS = os.environ.get("AAMIO_JS_CHECKOUT") or os.path.join(HERE, "..", "..", "aamio-js")

pytestmark = pytest.mark.skipif(not os.path.isdir(ADDON), reason="addons/files is not in this copy: the source package of the core leaves the add-ons out")


def run(*command, env=None, cwd=None, timeout=120):
    return subprocess.run(list(command), capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, cwd=cwd, timeout=timeout)


def editable(tmp_path):
    """aamio-files as pip install -e addons/files/python leaves it: a distribution whose files are its metadata, and the package in its checkout."""
    source = os.path.join(ADDON, "python")
    version = re.search(r'__version__ = "([^"]+)"', open(os.path.join(source, "src", "aamio_files", "__init__.py"), encoding="utf-8").read()).group(1)
    project = open(os.path.join(source, "pyproject.toml"), encoding="utf-8").read()
    assert '[project.entry-points."aamio.addons"]\nfiles = "aamio_files"' in project, "the entry point the metadata here copies"
    site = tmp_path / "site"
    info = site / ("aamio_files-%s.dist-info" % version)
    info.mkdir(parents=True)
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: aamio-files\nVersion: %s\n" % version, encoding="utf-8")
    (info / "entry_points.txt").write_text("[aamio.addons]\nfiles = aamio_files\n", encoding="utf-8")
    (info / "direct_url.json").write_text(json.dumps({"url": pathlib.Path(source).resolve().as_uri(), "dir_info": {"editable": True}}), encoding="utf-8")
    (info / "RECORD").write_text("".join("%s/%s,,\n" % (info.name, name) for name in ("METADATA", "entry_points.txt", "direct_url.json", "RECORD")), encoding="utf-8")
    return site


def own_tests(tmp_path, pattern, select=None, addons="", path=(), **extra):
    """The add-on's tests as its README runs them, with its temporary homes under tmp_path."""
    temp = tmp_path / "temp"
    temp.mkdir()
    env = {key: value for key, value in os.environ.items() if key != "AAMIO_JS_CHECKOUT" and not key.startswith("AAMIO_SIM_")}
    env.update(PYTHONPATH=os.pathsep.join([str(editable(tmp_path)), os.path.join(ADDON, "python", "src"), CORE, *path]), AAMIO_ADDONS=addons,
               TMP=str(temp), TEMP=str(temp), TMPDIR=str(temp), PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", **extra)
    words = ["-k", select] if select else []
    return run(sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", pattern, "-v", *words, env=env, cwd=ADDON, timeout=600)


def test_the_check_passes_on_the_add_on():
    done = run(sys.executable, "-B", os.path.join(ADDON, "check.py"))
    assert done.returncode == 0 and "0 to fix" in done.stdout, done.stdout + done.stderr


def test_files_check_catches_drift_in_the_root_manifest(tmp_path):
    root = tmp_path / "files"
    source = pathlib.Path(ADDON)
    for rel in ("check.py", "aamio-addon.json", "python/pyproject.toml",
                "python/src/aamio_files/__init__.py", "python/src/aamio_files/process.py",
                "python/src/aamio_files/aamio-addon.json"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / rel, root / rel)
    script = str(root / "check.py")
    assert run(sys.executable, "-B", script).returncode == 0
    manifest = root / "aamio-addon.json"
    manifest.write_text("{}", encoding="utf-8")
    result = run(sys.executable, "-B", script)
    assert result.returncode == 1 and "two copies" in result.stdout
    manifest.unlink()
    result = run(sys.executable, "-B", script)
    assert result.returncode == 1 and "root manifest" in result.stdout


def test_the_add_on_s_own_tests_pass_against_this_core(tmp_path):
    done = own_tests(tmp_path, "test_files.py")
    assert done.returncode == 0 and "Ran 76 tests" in done.stderr and "\nOK" in done.stderr, done.stderr[-3000:]


def test_the_ready_handshake_of_the_add_on_holds_against_this_core(tmp_path):
    done = own_tests(tmp_path, "test_ready.py")
    assert done.returncode == 0 and "Ran 25 tests" in done.stderr and "\nOK" in done.stderr, done.stderr[-3000:]


def through_the_stand_in_service(tmp_path, select):
    """One of the add-on's round trips through aamio-js's stand-in for the service, chosen by its name: each is a test of
    its own here, so they run beside each other and none waits for the others."""
    missing = [name for name, there in (("node", shutil.which("node")), ("aamio-js with node_modules", os.path.isdir(os.path.join(JS, "node_modules")))) if not there]
    if missing:
        pytest.skip("not found here: %s (AAMIO_JS_CHECKOUT)" % ", ".join(missing))
    done = own_tests(tmp_path, "test_roundtrip.py", select=select, AAMIO_JS_CHECKOUT=os.path.abspath(JS))
    assert done.returncode == 0 and "Ran 1 test" in done.stderr and "\nOK" in done.stderr and "skipped" not in done.stderr, done.stderr[-3000:]


def over_the_simulated_radio(tmp_path, select):
    """One of the add-on's round trips over the simulated radio from this repository, on 127.0.0.1, and no service: it
    needs no Node."""
    done = own_tests(tmp_path, "test_roundtrip.py", select=select, addons="aamio_sim_radio", path=(SIM,))
    assert done.returncode == 0 and "Ran 1 test" in done.stderr and "\nOK" in done.stderr and "skipped" not in done.stderr, done.stderr[-3000:]


def test_a_file_goes_between_two_homes_of_this_core(tmp_path):
    through_the_stand_in_service(tmp_path, "test_transfer_in_separate_processes")


def test_a_file_goes_back_to_the_reply_address_an_offer_named_with_no_read_between(tmp_path):
    # Finding 19 of the field round of 10 December 2026, as the field ran it.
    through_the_stand_in_service(tmp_path, "test_a_file_goes_back_to_the_reply_address_a_signed_offer_named_with_no_read_between")


# --ready between two homes of this core, in the cases the review of 1 January 2027 found.
def test_a_ready_receive_whose_inbox_is_renewed_still_answers(tmp_path):
    through_the_stand_in_service(tmp_path, "test_a_receive_whose_inbox_is_renewed_still_answers")


def test_a_ready_send_whose_inbox_is_renewed_still_hears_the_answer(tmp_path):
    through_the_stand_in_service(tmp_path, "test_a_send_whose_inbox_is_renewed_still_hears_the_answer")


def test_a_ready_sender_that_starts_again_is_answered(tmp_path):
    through_the_stand_in_service(tmp_path, "test_a_sender_that_starts_again_is_answered")


def test_an_offer_without_a_ready_request_is_declined_and_both_are_told_why(tmp_path):
    through_the_stand_in_service(tmp_path, "test_an_offer_without_a_ready_request_is_declined_and_both_are_told_why")


def test_a_file_goes_over_a_transport_between_two_homes_of_this_core(tmp_path):
    over_the_simulated_radio(tmp_path, "test_a_file_goes_over_a_transport_and_what_the_medium_cannot_carry_stops_before_the_offer")


def test_the_receiver_of_a_file_ends_with_code_4_when_the_sender_is_gone_after_it_was_stored(tmp_path):
    over_the_simulated_radio(tmp_path, "test_the_receiver_ends_with_code_4_when_the_sender_is_gone_after_the_file_was_stored")

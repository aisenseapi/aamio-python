"""Shared by every test file: the add-ons a test sees are the ones it made.

The add-on tests make a site of their own and put in it the add-ons they mean.
An add-on pip installed in the environment the suite runs in, as aamio-earshot
and aamio-qrcast are in a virtual environment for a release check, was listed
beside them, and a test that took the first row or counted the rows read the
environment instead of the code: ten of them failed there (the release check
of 28 November 2026). The core finds add-ons through
importlib.metadata.entry_points, so that is where the environment's own are
left out, in this process. A test that starts aamio as a process of its own
picks its row by name.
"""

import os
import sys
import threading
import time
from importlib import metadata

import pytest

GROUP = "aamio.addons"
_REPOSITORY = os.path.normcase(os.path.realpath(os.path.join(os.path.dirname(__file__), "..")))

# Start these slow integration tests early so one long radio or restart case
# does not hold up the end of a parallel run. Each case has its own homes and
# loopback peers, including the fake Ollama server when one is needed.
_SLOW_INTEGRATION_FILES = {
    "test_carrier_sim_radio.py",
    "test_carry_cross_runtime.py",
    "test_ollama_open.py",
    "test_ollama_worker.py",
    "test_transport_earshot_link.py",
    "test_transport_here.py",
    "test_transport_lan_cross.py",
    "test_transport_service.py",
    "test_transport_tcp.py",
}


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items):
    # xdist sets loadgroup on each worker before resetting its dist option.
    # The hook must add the marker before xdist builds the worker's node IDs.
    if not getattr(config.option, "loadgroup", False):
        return

    for item in items:
        # Both whole live modules and individual live cases use this opt-in
        # guard. Keep all calls to the public services on a single worker;
        # the normal per-host pacing and its shared ledger still apply.
        if any("AAMIO_LIVE=1" in mark.kwargs.get("reason", "") for mark in item.iter_markers("skipif")):
            item.add_marker(pytest.mark.xdist_group("live_services"))

    items.sort(key=lambda item: item.path.name not in _SLOW_INTEGRATION_FILES)


def _place(path):
    return os.path.normcase(os.path.realpath(str(path)))


# The folders on the path when the suite starts, the repository aside: where
# pip put what is installed. A test's own site comes later, under its tmp_path.
_ENVIRONMENT = {
    _place(entry) for entry in sys.path
    if entry and os.path.isdir(entry) and not (_place(entry) + os.sep).startswith(_REPOSITORY + os.sep) and _place(entry) != _REPOSITORY
}


def _installed_in_the_environment(point):
    dist = getattr(point, "dist", None)
    if dist is None:
        return False
    try:
        return _place(dist.locate_file("")) in _ENVIRONMENT
    except Exception:
        return False


@pytest.fixture(autouse=True)
def _only_the_add_ons_the_test_made(monkeypatch):
    real = metadata.entry_points

    def entry_points(**selection):
        found = real(**selection)
        if selection.get("group") != GROUP:
            return found
        return metadata.EntryPoints(point for point in found if not _installed_in_the_environment(point))

    monkeypatch.setattr(metadata, "entry_points", entry_points)


@pytest.fixture(autouse=True)
def _no_listener_left_running():
    """A test that starts a listener stops it, and is told so here when it does not.

    The service doubles answer at once, so a listener left running goes round without a pause until the process ends.
    One took a whole processor from every test after it, and a timing test in another file fell minutes later (the
    release check of 27 December 2026).
    """
    before = set(threading.enumerate())
    yield
    until = time.monotonic() + 3
    while True:
        left = [thread.name for thread in threading.enumerate() if thread not in before and thread.name.endswith(("(_listen)", "(_poll_loop)"))]
        if not left:
            return
        if time.monotonic() > until:
            pytest.fail("this test left its listener running (%s). End it with runtime.close(), or set runtime.stop." % ", ".join(left))
        time.sleep(0.05)

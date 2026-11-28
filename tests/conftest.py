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
from importlib import metadata

import pytest

GROUP = "aamio.addons"
_REPOSITORY = os.path.normcase(os.path.realpath(os.path.join(os.path.dirname(__file__), "..")))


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

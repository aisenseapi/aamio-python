"""Test repository sources in this process and its children. Use --noconftest for installed wheels."""
import os
from pathlib import Path
import sys

import pytest

PACKAGE = Path(__file__).resolve().parents[1]
REPO = PACKAGE.parents[1]
SOURCES = [PACKAGE / "src"]
if (REPO / "src/aamio/__init__.py").is_file():
    SOURCES.extend(p for p in (REPO / "src", REPO / "addons/lan/src", REPO / "addons/sim-radio/src",
                               REPO / "addons/serial/src") if p.is_dir())
sys.path[:0] = [str(path) for path in SOURCES]


@pytest.fixture(autouse=True)
def source_paths(monkeypatch):
    parts = [str(path) for path in SOURCES]
    if os.environ.get("PYTHONPATH"):
        parts.append(os.environ["PYTHONPATH"])
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(parts))
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")

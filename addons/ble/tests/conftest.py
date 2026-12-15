"""Use this checkout also in transport children. Pass --noconftest to test installed wheels."""
import os
from pathlib import Path
import sys

import pytest


HERE = Path(__file__).resolve().parents[1]
SOURCES = [HERE / "src"]
if (HERE.parents[1] / "src" / "aamio" / "__init__.py").is_file():
    SOURCES.append(HERE.parents[1] / "src")
sys.path[:0] = list(map(str, SOURCES))


@pytest.fixture(autouse=True)
def local_transport(monkeypatch):
    paths = list(map(str, SOURCES))
    if os.getenv("PYTHONPATH"):
        paths.append(os.environ["PYTHONPATH"])
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(paths))
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")

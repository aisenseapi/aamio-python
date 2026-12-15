"""Select a checkout explicitly. By default test installed packages."""
import os
from pathlib import Path
import sys

import pytest

if os.environ.get("AA_MQTT_TREE") == "1":
    package = Path(__file__).resolve().parents[1]
    checkout = package.parents[1]
    paths = [checkout / "src", package / "src"]
    paths.extend(checkout / "addons" / name / "src" for name in ("lan", "sim-radio", "earshot"))
    if not all(path.is_dir() for path in paths):
        raise pytest.UsageError("AA_MQTT_TREE=1 needs the aamio-python checkout with programs/mqtt")
    sys.path[:0] = [str(path) for path in paths]

    @pytest.fixture(autouse=True)
    def mqtt_checkout_paths(monkeypatch):
        previous = os.environ.get("PYTHONPATH")
        entries = [str(path) for path in paths]
        if previous:
            entries.append(previous)
        monkeypatch.setenv("PYTHONPATH", os.pathsep.join(entries))

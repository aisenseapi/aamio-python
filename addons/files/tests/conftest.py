"""Test repository sources in this process and its children. Use --noconftest for installed wheels."""
import json
import os
from pathlib import Path
import re
import sys

import pytest

PACKAGE = Path(__file__).resolve().parents[1]
REPO = PACKAGE.parents[1]
SOURCES = [PACKAGE / "python/src"]
if (REPO / "src/aamio/__init__.py").is_file():
    SOURCES.extend(p for p in (REPO / "src", REPO / "addons/lan/src", REPO / "addons/sim-radio/src",
                               REPO / "addons/serial/src") if p.is_dir())
sys.path[:0] = [str(path) for path in SOURCES]


@pytest.fixture(scope="session")
def checkout_site(tmp_path_factory):
    """Expose the real checkout entry points to child CLIs, like tests/test_addon_files.py."""
    if not (REPO / "src/aamio/__init__.py").is_file():
        return None
    site = tmp_path_factory.mktemp("editable")
    for name, project in (("files", PACKAGE / "python"), ("lan", REPO / "addons/lan"),
                          ("sim-radio", REPO / "addons/sim-radio")):
        module = "aamio_" + name.replace("-", "_")
        spec = (project / "pyproject.toml").read_text("utf8")
        entry = f'{name} = "{module}"'
        assert '[project.entry-points."aamio.addons"]\n' + entry in spec
        init = (project / "src" / module / "__init__.py").read_text("utf8")
        version = re.search(r'^__version__ = "([^"]+)"', init, re.M).group(1)
        info = site / f"{module}-{version}.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(
            f"Metadata-Version: 2.1\nName: aamio-{name}\nVersion: {version}\n", encoding="utf8")
        (info / "entry_points.txt").write_text(f"[aamio.addons]\n{name} = {module}\n", encoding="utf8")
        (info / "direct_url.json").write_text(json.dumps(
            {"url": project.as_uri(), "dir_info": {"editable": True}}), encoding="utf8")
        (info / "RECORD").write_text("".join(f"{info.name}/{key},,\n" for key in
            ("METADATA", "entry_points.txt", "direct_url.json", "RECORD")), encoding="utf8")
    return site


@pytest.fixture(autouse=True)
def source_paths(monkeypatch, checkout_site):
    parts = [str(path) for path in SOURCES]
    if checkout_site:
        parts.insert(0, str(checkout_site))
    if os.environ.get("PYTHONPATH"):
        parts.append(os.environ["PYTHONPATH"])
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(parts))
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")

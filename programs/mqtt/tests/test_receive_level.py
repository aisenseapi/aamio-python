from pathlib import Path
import runpy

import pytest

fresh_level = runpy.run_path(str(Path(__file__).resolve().parents[1] / "examples/receive_level.py"))["fresh_level"]


@pytest.mark.parametrize("now,changes,allowed", [
    (1300, {}, True), (1314, {}, False), (1301, {}, False), (999, {}, False),
    (1301, {"valid_until": 2000}, False), (1000, {"seq": 2}, False),
    (1000, {"sensor": "tank2"}, False), (1000, {"level_pct": True}, False),
    (1000, {"command": "act"}, False),
])
def test_value(now, changes, allowed):
    data = {"type": "mqtt.level.v1", "source": "local-broker", "unit": "%", "sensor": "tank1",
            "seq": 3, "measured_at": 1000, "valid_until": 1300, "level_pct": 42, **changes}
    msg = {"body": {"data": data}, "verified": True, "encrypted": True, "known_contact": True, "from_key": "k"}
    opts = dict(sender="k", sensor="tank1", now=now, last_seq=2, last_time=999)
    assert (fresh_level(msg, **opts) is not None) == allowed
    for key in ("verified", "encrypted", "known_contact", "from_key"):
        assert fresh_level({**msg, key: None}, **opts) is None

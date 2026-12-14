"""The local status beside the transports: when a transport counts as up, and the anonymous counts of what was sent.

A transport is up only once it has said ready, and after a down only once it has said ready again. A send is counted
by its medium and its outcome, never by its partner, its words or the name of an add-on the list does not know."""
import json
import threading
from types import SimpleNamespace

from aamio.local_status import Monitor, read_status, FILE
from aamio.transports import Service
from test_transport_service import homes, lan_env  # noqa: F401  (lan_env is a fixture)


def test_link_recovery_needs_ready_after_up():
    proc = SimpleNamespace(down_since=None, after_down=False, readied=False)
    service = SimpleNamespace(lock=threading.RLock(), running={
        "ble": dict(process=proc, carrier=object(), down=None)})
    assert Service.status(service)["ble"].startswith("down:")
    proc.readied = True
    assert Service.status(service) == {"ble": "up"}
    proc.down_since, proc.after_down = 0.0, True
    assert Service.status(service)["ble"].startswith("down:")
    proc.down_since = None
    assert Service.status(service)["ble"].startswith("down:")
    proc.after_down = False
    assert Service.status(service) == {"ble": "up"}


def test_aggregate_only_recorded_sends(lan_env):
    a, b = homes(lan_env)
    try:
        b.start(require_inbox=False)
        monitor = Monitor(a)
        monitor.start()
        assert "sends" not in read_status(a.home)
        assert a.send("b", "this is private")["status"] == "confirmed"
        monitor.sent("private-plugin", "unknown", 246, 10)
        monitor.sample()
        row = read_status(a.home)
        assert row["version"] == 2
        assert row["sends"]["lan"]["confirmed"] == 1
        assert row["sends"]["lan"]["bytes"] > len("this is private")
        assert row["sends"]["other"]["unknown"] == 1
        for secret in (a.keys.public, b.keys.public, "this is private", "private-plugin"):
            assert secret not in json.dumps(row)
        # Even a broken monitor cannot change the next receipt.
        monitor.sent = lambda *args: 1 / 0
        assert a.send("b", "another one")["status"] == "confirmed"
    finally:
        a.close()
        b.close()


def test_unknown_telemetry_is_never_repeated(lan_env):
    a, b = homes(lan_env)
    try:
        monitor = Monitor(a)
        monitor.sent("lan", "confirmed", 379, 19)
        monitor.sample()
        path = lan_env / "a" / FILE
        row = json.loads(path.read_text(encoding="utf8"))
        row["sends"]["lan"]["secret"] = "private"
        path.write_text(json.dumps(row), encoding="utf8")
        assert read_status(a.home) == {"state": "unknown", "reason": "unreadable"}
    finally:
        a.close()
        b.close()

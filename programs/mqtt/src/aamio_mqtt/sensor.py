"""Bounded measurement batches from one local broker to one pre-bound Aamio partner."""
import argparse
from contextlib import closing, suppress
import inspect
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

import paho.mqtt.client as mqtt
from aamio.crypto import unb64url
from aamio.errors import CodedLookupError, CodedRuntimeError, CodedValueError
from aamio.runtime import Runtime

MAX_AGE = 300
MAX_BYTES = 256
NETWORKS = tuple(ipaddress.IPv4Network(n) for n in ("127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))


def topic(sensor):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", sensor):
        raise ValueError("invalid sensor name")
    return f"aamio/sensors/{sensor}/level"


def unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate field")
    return result


def parse(sensor, msg, now, valid_for=MAX_AGE):
    if msg.topic != topic(sensor) or msg.retain or len(msg.payload) > MAX_BYTES:
        return None
    try:
        sample = json.loads(msg.payload.decode("ascii"), object_pairs_hook=unique)
    except ValueError:
        return None
    if (not isinstance(sample, dict) or set(sample) != {"seq", "measured_at", "level_pct"}
            or not all(type(x) is int for x in sample.values())
            or not 0 < sample["seq"] < 2**63 or not 0 <= sample["level_pct"] <= 100
            or not 0 <= now - sample["measured_at"] <= valid_for):
        return None
    return sample


class BrokerRefused(RuntimeError):
    """A connection or subscription was explicitly refused. Do not retry it."""


def _session(sensor, port, end, last, measured_since, valid_for=MAX_AGE):
    # A clean client per connection. No subscriptions or callbacks survive
    # the session that created them, even if the broker restarts in place.
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=mqtt.MQTTv311, reconnect_on_failure=False)
    channel = topic(sensor)
    selected = None
    active = False
    subscription = None
    handshake = min(end, time.monotonic() + 5)

    def connected(c, userdata, flags, reason, properties):
        nonlocal subscription
        if reason.is_failure:
            raise BrokerRefused("connection refused")
        result, subscription = c.subscribe(channel, qos=1)
        if result != mqtt.MQTT_ERR_SUCCESS:
            raise ConnectionError("subscription interrupted")

    def subscribed(c, userdata, mid, codes, properties):
        nonlocal active
        if subscription is None or mid != subscription or len(codes) != 1 or codes[0].is_failure:
            raise BrokerRefused("subscription refused")
        active = True
        print("listening", file=sys.stderr, flush=True)

    def received(c, userdata, msg):
        nonlocal selected
        if not active or selected is not None or time.monotonic() >= end:
            return
        value = parse(sensor, msg, int(time.time()), valid_for)
        if value is not None and value["seq"] > last and value["measured_at"] >= measured_since:
            selected = value

    client.on_connect = connected
    client.on_subscribe = subscribed
    client.on_message = received
    try:
        remaining = handshake - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("broker deadline")
        client.connect_timeout = min(remaining, 4)
        client.connect("127.0.0.1", port, keepalive=30)
        while selected is None:
            left = (end if active else handshake) - time.monotonic()
            if left <= 0:
                if active:
                    return None
                raise TimeoutError("broker handshake")
            result = client.loop(timeout=min(left, 0.2))
            if selected is None and result != mqtt.MQTT_ERR_SUCCESS:
                raise ConnectionError("broker disconnected")
        return selected
    finally:
        active = False
        with suppress(OSError):
            client.disconnect()


def listen(sensor, port, seconds, last, measured_since=0, valid_for=MAX_AGE):
    """Retry a lost local subscription within one original wait budget."""
    end = time.monotonic() + seconds
    pause = 0.25
    while True:
        try:
            return _session(sensor, port, end, last, measured_since, valid_for)
        except OSError as exc:
            left = end - time.monotonic()
            if left <= pause:
                raise ConnectionError("broker unavailable") from exc
            print("reconnecting", file=sys.stderr, flush=True)
            time.sleep(pause)
            pause = min(2.0, pause * 2)


def validate_policy(via, valid_for, interval=0):
    if not isinstance(via, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", via):
        raise ValueError("invalid transport")
    if type(valid_for) is not int or not 1 <= valid_for <= 3600:
        raise ValueError("validity must be 1..3600 seconds")
    if type(interval) is not int or not 0 <= interval <= 3600:
        raise ValueError("invalid minimum interval")
    if via == "earshot-link" and (valid_for < 300 or interval < 300):
        raise ValueError("sound requires a validity and minimum interval of at least 300 seconds")


def check_route(runtime, name, key, via="lan"):
    partner = runtime.partner_by_name(name)
    if partner is None or partner["key"] != key:
        raise ValueError("partner mismatch")
    service = runtime.transport_service()
    routes = service.config.routes(key) if service else []
    if len(routes) != 1 or routes[0]["transport"] != via or service.profile_for(unb64url(key))["mode"] != "sealed":
        raise ValueError("expected exactly one sealed route on the selected transport")
    if via == "earshot-link" and service.profile_for(unb64url(key)).get("challenge_window", 0) < 300:
        raise ValueError("sound requires a slow profile with a challenge window of at least 300 seconds")


class RouteRefused(ValueError):
    """Only fixed diagnostic codes may be returned to the operator."""


def preflight(runtime, key, via, sensor, valid_for):
    # The smallest possible report, ignoring 'seen', retries and handshake.
    # 'seconds' is a conservative wait, not a physical lower bound.
    report = level_report(sensor, dict(seq=1, measured_at=int(time.time()), level_pct=0), valid_for)
    body = {"from": runtime.keys.hash[:8], "data": report}
    size = len(json.dumps(body, separators=(",", ":")).encode("utf8"))
    limits = runtime.transport_service().limits(unb64url(key), size=size)
    if limits["via"] != via or not limits["sealed"] or size > limits["max_content"]:
        raise RouteRefused("route_mismatch_or_too_small")
    if limits["least"] > valid_for:
        raise RouteRefused("validity_shorter_than_transmission")


def level_report(sensor, sample, valid_for):
    return {"type": "mqtt.level.v1", "sensor": sensor, "source": "local-broker",
            "unit": "%", "valid_until": sample["measured_at"] + valid_for, **sample}


def ledger(home):
    db = sqlite3.connect(home / "mqtt-level.sqlite3")
    db.execute("PRAGMA synchronous=FULL")
    db.execute("""CREATE TABLE IF NOT EXISTS levels (
        sensor TEXT PRIMARY KEY, partner TEXT NOT NULL, seq INTEGER NOT NULL, outcome TEXT NOT NULL)""")
    # An existing pilot ledger keeps its sequence floor during the upgrade.
    db.execute("""CREATE TABLE IF NOT EXISTS measured (
        sensor TEXT PRIMARY KEY, measured_at INTEGER NOT NULL)""")
    # The reservation survives an abrupt stop. A separate receipt can be
    # appended once. An absent receipt means unknown, never safe to retry.
    db.execute("""CREATE TABLE IF NOT EXISTS attempts (
        id INTEGER PRIMARY KEY, sensor TEXT NOT NULL, partner TEXT NOT NULL,
        seq INTEGER NOT NULL, measured_at INTEGER, initial TEXT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS recent ON attempts(sensor, partner, id)")
    db.execute("""CREATE TABLE IF NOT EXISTS results (
        attempt INTEGER PRIMARY KEY, outcome TEXT NOT NULL, error TEXT)""")
    with db:
        db.execute("""INSERT INTO attempts(sensor,partner,seq,measured_at,initial)
            SELECT l.sensor,l.partner,l.seq,m.measured_at,l.outcome
            FROM levels l LEFT JOIN measured m ON m.sensor=l.sensor
            WHERE NOT EXISTS (SELECT 1 FROM attempts a
                              WHERE a.sensor=l.sensor AND a.partner=l.partner)""")
    return db


def measured_since(db, sensor):
    row = db.execute("SELECT measured_at FROM measured WHERE sensor=?", (sensor,)).fetchone()
    return row[0] if row else 0


def previous(db, sensor, key):
    row = db.execute("SELECT partner,seq,outcome FROM levels WHERE sensor=?", (sensor,)).fetchone()
    if row and row[0] != key:
        raise ValueError("changed destination")
    return (row[1], row[2]) if row else (0, "empty")


def forward(runtime, db, sensor, name, key, sample, *, via="lan", valid_for=MAX_AGE, interval=0):
    validate_policy(via, valid_for, interval)
    check_route(runtime, name, key, via)
    # The broker parser is not the only caller. Do not allow a mapping to
    # override signed destination metadata, unit, source or expiry on this path.
    if (not isinstance(sample, dict) or set(sample) != {"seq", "measured_at", "level_pct"}
            or any(type(v) is not int for v in sample.values())
            or not 0 < sample["seq"] < 2**63 or not 0 <= sample["level_pct"] <= 100
            or not 0 <= sample["measured_at"] <= 0xffffffff-valid_for):
        raise ValueError("invalid sample")
    if "local_send_until" not in inspect.signature(Runtime.send).parameters:
        raise RuntimeError("this example requires a core with local_send_until")
    seq = sample["seq"]
    with db:
        db.execute("BEGIN IMMEDIATE")
        last, outcome = previous(db, sensor, key)
        if seq <= last:
            return {"status": "ignored", "last_seq": last, "last_outcome": outcome}
        prior_time = measured_since(db, sensor)
        if (sample["measured_at"] < prior_time
                or not 0 <= int(time.time()) - sample["measured_at"] <= valid_for):
            return {"status": "stale"}
        if last and sample["measured_at"] < prior_time + interval:
            return {"status":"rate_limited", "last_seq":last}
        # A crash after this commit can lose a report. Never replay on uncertainty.
        db.execute("INSERT OR REPLACE INTO levels VALUES (?,?,?,?)", (sensor, key, seq, "unknown"))
        db.execute("INSERT OR REPLACE INTO measured VALUES (?,?)", (sensor, sample["measured_at"]))
        attempt = db.execute("""INSERT INTO attempts(sensor,partner,seq,measured_at,initial)
            VALUES (?,?,?,?,'unknown')""", (sensor, key, seq, sample["measured_at"])).lastrowid
    report = level_report(sensor, sample, valid_for)
    try:
        sent = runtime.send(key, data=report, local_send_until=report["valid_until"])
    except (CodedRuntimeError, CodedValueError, CodedLookupError) as exc:
        # Only explicit pre-queue refusals from this version of the carry core.
        # Future or unexpected codes must leave the reservation in place.
        code = exc.error_code
        if code not in {"carry_not_sent", "transport_down", "carry_too_large", "frame_too_small", "carry_local_expired"}:
            return {"status": "unknown", "seq": seq, "error": code}
        with db:
            db.execute("INSERT INTO results VALUES (?, 'not_sent', ?)", (attempt, code))
            changed = db.execute("DELETE FROM levels WHERE sensor=? AND partner=? AND seq=?",
                                 (sensor, key, seq)).rowcount
            if changed:
                db.execute("DELETE FROM measured WHERE sensor=?", (sensor,))
                if last:
                    db.execute("INSERT INTO levels VALUES (?,?,?,?)", (sensor, key, last, outcome))
                if prior_time:
                    db.execute("INSERT INTO measured VALUES (?,?)", (sensor, prior_time))
        return {"status": "not_sent", "seq": seq, "error": code}
    except Exception as exc:
        return {"status": "unknown", "seq": seq, "error": type(exc).__name__}
    if isinstance(sent, dict) and sent.get("via") == via and sent.get("status") == "confirmed":
        with db:
            db.execute("INSERT INTO results VALUES (?, 'confirmed', NULL)", (attempt,))
            db.execute("UPDATE levels SET outcome='confirmed' WHERE sensor=? AND seq=? AND partner=?",
                       (sensor, seq, key))
        return {"status": "confirmed", "seq": seq}
    return {"status": "unknown", "seq": seq}


def peer_address(runtime, key):
    peer, _, port = os.environ.get("AAMIO_LAN_PEERS", "").partition(":")
    ip = ipaddress.IPv4Address(peer)
    if (os.environ.get("AAMIO_LAN_BROADCAST") != "none" or not re.fullmatch("[1-9][0-9]{0,4}", port)
            or int(port) > 65535 or not any(ip in net for net in NETWORKS) or peer.endswith((".0", ".255"))):
        raise ValueError("configure one LAN peer and disable broadcast")
    expected = f"lan:{peer}:{port}"
    svc = runtime.transport_service()
    hint = svc.config.addresses().get(key, {}).get("lan", {}).get("address")
    contact = svc.contact_routes().get(key)
    if any(value and value != expected for value in (hint, contact)):
        raise ValueError("conflicting address")
    return expected


def read_status(home, sensor, key, history=False):
    path = home / "mqtt-level.sqlite3"
    if not path.exists():
        return {"status": "empty", "last_seq": 0, **({"history": []} if history else {})}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        last, outcome = previous(db, sensor, key)
        result = {"status": outcome, "last_seq": last}
        if history:
            result["history"] = []
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='attempts'").fetchone():
                rows = db.execute("""SELECT a.id,a.seq,a.measured_at,COALESCE(r.outcome,a.initial),r.error
                    FROM attempts a LEFT JOIN results r ON r.attempt=a.id
                    WHERE a.sensor=? AND a.partner=? ORDER BY a.id DESC LIMIT 20""", (sensor, key))
                result["history"] = [dict(zip(("attempt","seq","measured_at","status","error"), row)) for row in rows]
        return result


def run(args):
    topic(args.sensor)
    if args.status:
        return read_status(args.home, args.sensor, args.expect_key, getattr(args, "history", False))
    if not args.to:
        raise ValueError("recipient missing")
    if not (args.home / "key").is_file() or not (args.home / "partners.json").is_file():
        raise ValueError("use an existing, dedicated Aamio home")
    runtime = Runtime(home=str(args.home), host="http://127.0.0.1:9", archive=False)
    try:
        via = getattr(args, "via", "lan")
        valid_for = getattr(args, "valid_for", MAX_AGE)
        interval = getattr(args, "min_interval", 0)
        count = getattr(args, "count", 1)
        validate_policy(via, valid_for, interval)
        check_route(runtime, args.to, args.expect_key, via)
        if via == "lan":
            peer_address(runtime, args.expect_key)
        else:
            preflight(runtime, args.expect_key, via, args.sensor, valid_for)
        db = ledger(args.home)
        try:
            series = []
            for _ in range(count):
                last, outcome = previous(db, args.sensor, args.expect_key)
                sample = listen(args.sensor, args.port, args.seconds, last,
                                measured_since(db, args.sensor), valid_for)
                if sample is None:
                    result = {"status": "no_fresh_sample", "last_seq": last, "last_outcome": outcome}
                else:
                    if via == "lan":
                        peer_address(runtime, args.expect_key)
                    remaining = sample["measured_at"] + valid_for + 1 - int(time.time())
                    # A work budget caps Runtime.send at 30s and disables medium-specific
                    # stretching. Let the carrier size the wait on slow transports.
                    # local_send_until still stops handing off stale frames.
                    runtime.work_budget = max(1, min(8, remaining)) if via == "lan" else None
                    result = forward(runtime, db, args.sensor, args.to, args.expect_key, sample,
                                     via=via, valid_for=valid_for, interval=interval)
                series.append(result)
                if result["status"] != "confirmed":
                    break
            if count == 1:
                return result
            return {"status": series[-1]["status"], "via":via, "samples":series}
        finally:
            db.close()
    finally:
        runtime.close()


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False,
                                      description="Forward bounded level measurements from a trusted local MQTT broker.")
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--sensor", required=True)
    parser.add_argument("--to", help="required for forwarding")
    parser.add_argument("--expect-key", required=True, help="full pinned partner public key")
    parser.add_argument("--via", default="lan", help="one pinned sealed transport, default lan")
    parser.add_argument("--valid-for", type=int, default=MAX_AGE, help="lifetime from measured_at, 1..3600 s")
    parser.add_argument("--min-interval", type=int, default=None, help="minimum spacing in measurement seconds")
    parser.add_argument("--count", type=int, default=1, help="bounded batch, 1..100, stops on uncertainty")
    parser.add_argument("--port", type=int, default=1883, help="broker port on 127.0.0.1")
    parser.add_argument("--seconds", type=int, default=30, help="total broker wait per sample, including reconnects, 1..3600")
    parser.add_argument("--status", action="store_true", help="show last local result without subscribing")
    parser.add_argument("--history", action="store_true", help="with --status, include the latest 20 attempts")
    args = parser.parse_args()
    if args.history and not args.status:
        parser.error("--history requires --status")
    if not args.status and not args.to:
        parser.error("forwarding requires --to")
    if args.min_interval is None:
        args.min_interval = 300 if args.via == "earshot-link" else 0
    try:
        validate_policy(args.via, args.valid_for, args.min_interval)
    except ValueError as exc:
        parser.error(str(exc))
    if not 1 <= args.count <= 100:
        parser.error("count must be in 1..100")
    if not 1 <= args.seconds <= 3600 or not 1 <= args.port <= 65535:
        parser.error("invalid timeout or port")
    try:
        result = run(args)
    except RouteRefused as exc:
        result = {"status": "stopped", "error": str(exc)}
    except Exception as exc:
        result = {"status": "stopped", "error": type(exc).__name__}
    print(json.dumps(result, separators=(",", ":")))
    return 0 if result["status"] == "confirmed" or args.status and result["status"] != "stopped" else 2


if __name__ == "__main__":
    sys.exit(main())

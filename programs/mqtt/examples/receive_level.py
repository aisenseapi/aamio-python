"""Read a verified Runtime.read result for display. No actuator or outgoing I/O."""


def fresh_level(message, *, sender, sensor, now, last_seq, last_time, valid_for=300):
    """Return a fresh display sample or None. The caller persists the two floors."""
    if (not isinstance(message, dict) or not sender or message.get("from_key") != sender
            or not all(message.get(k) is True for k in ("verified", "encrypted", "known_contact"))):
        return None
    body = message.get("body")
    data = body.get("data") if isinstance(body, dict) else None
    fixed = {"type": "mqtt.level.v1", "source": "local-broker", "unit": "%", "sensor": sensor}
    values = {"seq", "measured_at", "valid_until", "level_pct"}
    if (not isinstance(data, dict) or set(data) != set(fixed) | values
            or any(data[k] != v for k, v in fixed.items())
            or any(type(data[k]) is not int for k in values)):
        return None
    timestamp = data["measured_at"]
    if (not 0 <= last_seq < data["seq"] < 2**63 or not 0 <= data["level_pct"] <= 100
            or type(valid_for) is not int or not 1 <= valid_for <= 3600
            or data["valid_until"] != timestamp + valid_for
            or not last_time <= timestamp <= now <= data["valid_until"]):
        return None
    return {k: data[k] for k in ("seq", "measured_at", "level_pct")}

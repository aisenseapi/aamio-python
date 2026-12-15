"""Plan sealed, challenged MQTT measurement runs from counts only. No I/O except CLI."""
import argparse
import json

PARTNER_LIMIT = 10_000
HOME_LIMIT = 100_000
CODES = {"within_estimate": 0, "over_budget": 4, "depends_on_reuse": 3}


def number(name, value, minimum, maximum):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"{name} must be an integer in {minimum}..{maximum}")
    return value


def counts(state, partner):
    """Optional adapter for a locked, already loaded CarryState. Never loads a home."""
    if state.broken:
        raise ValueError("cannot estimate from a failed state")
    if not isinstance(partner, bytes) or len(partner) != 32:
        raise ValueError("expected an existing peer's raw public key")
    return state._records(partner), state._records()


def slots(used, reserve):
    partner, home = used
    number("partner records", partner, 0, PARTNER_LIMIT)
    number("home records including this partner", home, partner, HOME_LIMIT)
    free = min(PARTNER_LIMIT - partner, HOME_LIMIT - home)
    return max(0, free - reserve)


def ceil_div(n, step):
    return (n + step - 1) // step


def plan(*, sender, receiver, seconds, interval, batch=1, lifetime=600, window=60, reserve=0):
    """One stream from t=0, half-open time horizon. Never credit future pruning."""
    number("seconds", seconds, 1, 2**32 - 1)
    number("interval", interval, 6, 2**32 - 1)
    number("batch", batch, 1, 100)
    number("window", window, 10, 600)
    number("lifetime", lifetime, window + 1, 86_400)
    number("reserve", reserve, 0, PARTNER_LIMIT)
    available = (slots(sender, reserve), slots(receiver, reserve))
    samples = ceil_div(seconds, interval)
    # Carrier.usable_session compares age strictly to lifetime minus challenge window.
    reuse = ceil_div(lifetime - window, interval)

    def scenario(per_session):
        def sessions(n):
            full, tail = divmod(n, batch)
            return full * ceil_div(batch, per_session) + ceil_div(tail, per_session)

        def cost(n):
            opened = sessions(n)
            return n + opened, n + 2 * opened

        def blockers(n):
            return [side for side, need, free in zip(("sender", "receiver"), cost(n), available)
                    if need > free]

        # Last complete sample before either side cannot fit another. A failed
        # partial handshake can itself consume records. Do not model it as free.
        low, high = 0, min(available) + 1
        while high - low > 1:
            mid = (low + high) // 2
            if blockers(mid):
                high = mid
            else:
                low = mid
        tx, rx = cost(samples)
        return {"sessions": sessions(samples), "sender_needed": tx, "receiver_needed": rx,
                "complete_before_limit": low, "first_over_sample": high,
                "first_over_at_s": low * interval, "first_limit": blockers(high),
                "fits": low >= samples}

    expected = scenario(reuse)
    fresh = scenario(1)
    status = ("over_budget" if not expected["fits"] else
              "depends_on_reuse" if not fresh["fits"] else "within_estimate")
    return {"status": status, "scope": "estimated_record_counts_only",
            "samples": samples, "reserve_per_side": reserve,
            "sender_free_after_reserve": available[0], "receiver_free_after_reserve": available[1],
            "planned": expected, "restart_each_sample": fresh}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    for name in ("sender", "receiver"):
        parser.add_argument("--" + name, type=int, nargs=2, required=True,
                            metavar=("PARTNER", "TOTAL"), help="used records for peer and whole home")
    parser.add_argument("--seconds", type=int, required=True, help="run duration (exclusive end)")
    parser.add_argument("--interval", type=int, required=True, help="requested spacing, at least 6 s")
    parser.add_argument("--batch", type=int, default=1, help="MQTT --count per process (1..100)")
    parser.add_argument("--lifetime", type=int, default=600, help="carry profile lifetime in seconds")
    parser.add_argument("--window", type=int, default=60, help="carry challenge window in seconds")
    parser.add_argument("--reserve", type=int, default=0, help="additional free records kept per side")
    try:
        result = plan(**vars(parser.parse_args(argv)))
    except ValueError as error:
        parser.error(str(error))
    print(json.dumps(result, indent=2))
    return CODES[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())

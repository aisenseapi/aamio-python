"""The owner's rules for taking a file offer without being asked (receive --accept-if).

A rule is the owner's consent, written on the command line before anything arrives. It names
the file, or its SHA-256, and may bound its size: name=report-*.txt,max-bytes=4096 or
sha256=<64 hex>. Every condition in a rule must hold, and any one rule may accept. An offer
no rule fits is declined, never taken. Without rules the owner is asked on the terminal.
"""
import fnmatch
import re

LIMIT = 16 * 1024
WILD = "*?"


def parse_rule(text, limit=LIMIT):
    """One rule from its text, or ValueError saying what is wrong with it."""
    rule = {}
    for part in text.split(","):
        key, sep, value = part.partition("=")
        if not sep or key not in ("name", "max-bytes", "sha256") or key in rule or not value:
            raise ValueError(f'"{text}" is not a rule. Write name=..., max-bytes=... and sha256=..., '
                             "separated by commas, each at most once.")
        if key == "max-bytes":
            if not re.fullmatch(r"[0-9]{1,%d}" % len(str(limit)), value) or int(value) > limit:
                raise ValueError(f"max-bytes is a whole number from 0 to {limit}.")
            rule[key] = int(value)
        elif key == "sha256":
            if not re.fullmatch(r"[0-9a-fA-F]{64}", value):
                raise ValueError("sha256 is 64 hexadecimal characters.")
            rule[key] = value.lower()
        else:
            # The characters a file name may have here, and * and ?: no [, /, \ or anything else
            # fnmatch would read as more than a name.
            if (len(value) > 96 or not all(c.isalnum() or c in " ._-" + WILD for c in value)
                    or all(c in WILD for c in value)):
                raise ValueError("name is a filename, or a pattern with * and ?, with at least one ordinary character "
                                 "and no slashes.")
            rule[key] = value
    if "name" not in rule and "sha256" not in rule:
        raise ValueError(f'"{text}" needs name or sha256, so that a rule never accepts just anything.')
    return rule


def parse_rules(texts, limit=LIMIT):
    return [parse_rule(text, limit) for text in texts]


def mismatch(rule, offer):
    """Why the offer does not fit the rule, or None when it does."""
    if "name" in rule and not fnmatch.fnmatchcase(offer["name"], rule["name"]):
        return f"the name {offer['name']} does not fit {rule['name']}"
    if "max-bytes" in rule and offer["size"] > rule["max-bytes"]:
        return f"{offer['size']} bytes is more than {rule['max-bytes']}"
    if "sha256" in rule and offer["sha256"] != rule["sha256"]:
        return "the SHA-256 is not the one in the rule"
    return None


def decide(rules, offer):
    """(accepted, why) for an offer the add-on has already checked with inspect."""
    reasons = []
    for number, rule in enumerate(rules, 1):
        why = mismatch(rule, offer)
        if why is None:
            return True, f"rule {number} fits"
        reasons.append(f"rule {number}: {why}")
    return False, "no rule fits (" + "; ".join(reasons) + ")"

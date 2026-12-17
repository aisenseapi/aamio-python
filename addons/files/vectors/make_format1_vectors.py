"""Format-1 vectors for aamio-files, written from the Python edition, which the Node and PHP editions and the browser
core meet. Run with the folder that holds the package aamio_files and the files to write, the same bytes to each: the
one beside this script, and the copy the Python distribution ships in its package:

    python -I -X utf8 vectors/make_format1_vectors.py python/src vectors/format1.json python/src/aamio_files/format1.json

Every outcome is what the Python edition does: a name it takes or refuses, an offer it inspects, the offer it makes of
a file, the frame it finds in a message, a data packet it stores or refuses, and an owner's accept rule it reads and
decides. Frames, entries and packets are kept as JSON text, so that 1 and 1.0, NaN and a repeated key reach each
edition the way Python's json reads them. Content is either base64 or one byte repeated, as {"repeat": 7, "count": 16384}.
"""
import base64
import hashlib
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from aamio_files import __version__, accept_rules, files, transfer  # noqa: E402

ID = "0123456789abcdef0123456789abcdef"
OTHER_ID = "f" * 32
KEY = "partner-key-as-the-core-gives-it-0000000000"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def text(value):
    return json.dumps(value, ensure_ascii=False)


def content(data):
    if len(data) > 64 and len(set(data)) == 1:
        return {"repeat": data[0], "count": len(data)}
    return {"base64": base64.b64encode(data).decode("ascii")}


def outcome(call):
    try:
        return {"ok": True, "value": call()}
    except files.Invalid as error:
        return {"ok": False, "reason": error.reason, "fix": str(error)}


def without_value(result):
    return {k: v for k, v in result.items() if k != "value"}


# Names, as files.name_on_disk takes or refuses them.
NAMES = ["rapport.txt", "a", "Ab9", "Øvelse 1.txt", "日本語.txt", "a-b_c.d e", "a  b", "ß.txt", "١٢٣", "ⅷ", "²",
         "a" * 96, "a" * 97, "ø" * 90, "ø" * 91, "a" * 60 + "ø" * 36,
         "", " a", "a ", "a.", ".a", "-a", "_a", "a/b", "a\\b", "a:b", "a*b", "a\tb", "á", "😀", "a😀",
         "CON", "con.txt", "CON .txt", "Con.tar.gz", "NUL", "LPT1", "LPT0", "COM9", "COM¹", "COM¹.txt", "COM⁴",
         "AUX1", "CONIN$", "conout$.log", 5, None, ["a"], True]
names = [{"name": name, **without_value(outcome(lambda name=name: files.name_on_disk(name)))} for name in NAMES]

# Offers, as files.inspect takes or refuses them.
good_offer = {"v": 1, "kind": "offer", "id": ID, "name": "rapport.txt", "size": 400, "sha256": "ab" * 32}
good_text = text(good_offer)
OFFERS = [
    ("good", good_text),
    ("size 0", text({**good_offer, "size": 0})),
    ("size 16384", text({**good_offer, "size": 16384})),
    ("size 16385", text({**good_offer, "size": 16385})),
    ("size -1", text({**good_offer, "size": -1})),
    ("size 1.0", good_text.replace('"size": 400', '"size": 1.0')),
    ("size true", text({**good_offer, "size": True})),
    ("size text", text({**good_offer, "size": "400"})),
    ("v 1.0", good_text.replace('"v": 1', '"v": 1.0', 1)),
    ("v true", text({**good_offer, "v": True})),
    ("v 2", text({**good_offer, "v": 2})),
    ("v NaN", good_text.replace('"v": 1', '"v": NaN', 1)),
    ("kind data", text({**good_offer, "kind": "data"})),
    ("extra key", text({**good_offer, "more": 1})),
    ("no sha256", text({k: v for k, v in good_offer.items() if k != "sha256"})),
    ("id upper case", text({**good_offer, "id": ID.upper()})),
    ("id 31", text({**good_offer, "id": ID[:31]})),
    ("id number", text({**good_offer, "id": 5})),
    ("sha256 upper case", text({**good_offer, "sha256": "AB" * 32})),
    ("sha256 63", text({**good_offer, "sha256": "a" * 63})),
    ("name CON", text({**good_offer, "name": "CON"})),
    ("name with slash", text({**good_offer, "name": "a/b"})),
    ("name number", text({**good_offer, "name": 5})),
    ("repeated key, the last wins", good_text[:-1] + ', "size": 16385}'),
    ("a list", "[]"),
    ("null", "null"),
    ("a number", "5"),
]
offers = [{"label": label, "frame_json": frame_json,
           **without_value(outcome(lambda frame_json=frame_json: files.inspect(json.loads(frame_json))))}
          for label, frame_json in OFFERS]

# The offer the Python edition makes of a file; the id is its one random part and is given here.
FROM_BYTES = [("rapport.txt", b"hei\n" * 100), ("tom.txt", b""), ("full.bin", bytes([7]) * 16384),
              ("Øvelse 1.txt", "ø".encode()), ("日本語.txt", "日本".encode()), ("over.bin", bytes([7]) * 16385),
              ("CON", b"x"), ("a/b", b"x")]
offers_from_bytes = []
for name, data in FROM_BYTES:
    result = outcome(lambda name=name: files.name_on_disk(name))
    if result["ok"]:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / name
            path.write_bytes(data)
            result = outcome(lambda path=path: files.offer(path))
        if result["ok"]:
            result["value"]["id"] = ID
    entry = {"name": name, "content": content(data), "id": ID}
    entry.update({"frame": result["value"]} if result["ok"] else {"reason": result["reason"]})
    offers_from_bytes.append(entry)

# What the other kinds look like for an agreement, and the text a message carries with each.
agreement = {"v": 1, "kind": "offer", "id": ID, "name": "rapport.txt", "size": 400, "sha256": "ab" * 32}
controls = [{"kind": kind, "frame": transfer.response(kind, agreement), "text": "aamio-files " + kind}
            for kind in ("accept", "decline", "cancel", "failed", "saved")]


def control(kind, **changes):
    return {**transfer.response(kind, agreement), **changes}


GOOD = {"verified": True, "encrypted": True, "signed": True, "from_key": KEY}


def entry(frame=None, body=None, **flags):
    if body is None:
        kind = frame.get("kind") if isinstance(frame, dict) else "x"
        body = {"from": "0" * 8, "text": "aamio-files %s" % kind, "data": {"files": frame}, "seen": "0" * 64}
    return text({**GOOD, **flags, "body": body})


accept_text = entry(control("accept"))
FRAMES = [
    ("accept", accept_text, ["accept", "decline"], agreement, True),
    ("decline", entry(control("decline")), ["accept", "decline"], agreement, True),
    ("saved", entry(control("saved")), ["saved", "failed"], agreement, True),
    ("failed", entry(control("failed")), ["saved", "failed"], agreement, True),
    ("cancel", entry(control("cancel")), ["cancel"], agreement, True),
    ("accept with no agreement", accept_text, ["accept"], None, True),
    ("accept not waited for", accept_text, ["data"], agreement, True),
    ("accept of another transfer", entry(control("accept", id=OTHER_ID)), ["accept"], agreement, True),
    ("accept of other content", entry(control("accept", sha256="cd" * 32)), ["accept"], agreement, True),
    ("accept with a key more", entry(control("accept", more=1)), ["accept"], agreement, True),
    ("accept without sha256", entry({k: v for k, v in control("accept").items() if k != "sha256"}), ["accept"], None, True),
    ("accept v 1.0", accept_text.replace('"v": 1', '"v": 1.0', 1), ["accept"], agreement, True),
    ("accept v true", entry(control("accept", v=True)), ["accept"], agreement, True),
    ("accept v 2", entry(control("accept", v=2)), ["accept"], agreement, True),
    ("data, keys checked when stored", entry(control("data", base64="AAAA", more=1)), ["data"], agreement, True),
    ("offer, keys checked when inspected", entry({**agreement, "more": 1}), ["offer"], None, True),
    ("no data", entry(body={"from": "0" * 8, "text": "hei"}), ["accept"], None, True),
    ("files is a list", entry(body={"from": "0" * 8, "text": "aamio-files accept", "data": {"files": [1]}}),
     ["accept"], None, True),
    ("data is text", entry(body={"from": "0" * 8, "text": "aamio-files accept", "data": "x"}), ["accept"], None, True),
    ("body is text", entry(body="aamio-files accept"), ["accept"], None, True),
    ("not verified", entry(control("accept"), verified=False), ["accept"], agreement, False),
    ("not sealed", entry(control("accept"), encrypted=False), ["accept"], agreement, False),
    ("not signed", entry(control("accept"), signed=False), ["accept"], agreement, False),
    ("a replay", entry(control("accept"), replay=True), ["accept"], agreement, False),
    ("a replay not known", entry(control("accept"), replay_unknown=True), ["accept"], agreement, False),
    ("from another key", entry(control("accept"), from_key="another-key-000000000000000000000000000000"),
     ["accept"], agreement, False),
]
frames = [{"label": label, "entry_json": entry_json, "key": KEY, "kinds": kinds, "agreement": agreed,
           "body_only": body_only, "frame": transfer.frame_of(json.loads(entry_json), KEY, kinds, agreed)}
          for label, entry_json, kinds, agreed, body_only in FRAMES]

# Data packets, as files.store takes or refuses them for an accepted offer.
data = b"hei\n" * 100
accepted = {"v": 1, "kind": "offer", "id": ID, "name": "rapport.txt", "size": len(data), "sha256": sha(data)}
good_packet = {"v": 1, "kind": "data", "id": ID, "sha256": sha(data), "base64": base64.b64encode(data).decode("ascii")}
packet_text = text(good_packet)
changed = b"Hei\n" + data[4:]
PACKETS = [
    ("good", accepted, packet_text),
    ("v 1.0", accepted, packet_text.replace('"v": 1', '"v": 1.0', 1)),
    ("v NaN", accepted, packet_text.replace('"v": 1', '"v": NaN', 1)),
    ("base64 a number", accepted, text({**good_packet, "base64": "__F__"}).replace('"__F__"', "1.0")),
    ("a key more", accepted, text({**good_packet, "more": 1})),
    ("no base64", accepted, text({k: v for k, v in good_packet.items() if k != "base64"})),
    ("kind saved", accepted, text({**good_packet, "kind": "saved"})),
    ("another transfer", accepted, text({**good_packet, "id": OTHER_ID})),
    ("other content named", accepted, text({**good_packet, "sha256": "cd" * 32})),
    ("too short", accepted, text({**good_packet, "base64": good_packet["base64"][4:]})),
    ("a character outside base64", accepted, text({**good_packet, "base64": "*" + good_packet["base64"][1:]})),
    ("a letter outside ASCII", accepted, text({**good_packet, "base64": "ø" + good_packet["base64"][1:]})),
    ("padding in the middle", accepted,
     text({**good_packet, "base64": good_packet["base64"][:2] + "=" + good_packet["base64"][3:]})),
    ("the content changed", accepted,
     text({**good_packet, "base64": base64.b64encode(changed).decode("ascii")})),
    ("a list", accepted, "[]"),
    ("empty file", {**accepted, "size": 0, "sha256": sha(b"")},
     text({**good_packet, "sha256": sha(b""), "base64": ""})),
    ("empty file with padding", {**accepted, "size": 0, "sha256": sha(b"")},
     text({**good_packet, "sha256": sha(b""), "base64": "===="})),
    ("one byte", {**accepted, "size": 1, "sha256": sha(b"x")}, text({**good_packet, "sha256": sha(b"x"), "base64": "eA=="})),
    ("one byte unpadded", {**accepted, "size": 1, "sha256": sha(b"x")}, text({**good_packet, "sha256": sha(b"x"), "base64": "eA"})),
]
packets = []
for label, agreed, packet_json in PACKETS:
    with tempfile.TemporaryDirectory() as folder:
        result = outcome(lambda agreed=agreed, packet_json=packet_json, folder=folder:
                         files.store(agreed, json.loads(packet_json), folder))
        if result["ok"]:
            saved = Path(result["value"]["path"]).read_bytes()
    item = {"label": label, "agreement": agreed, "packet_json": packet_json}
    if result["ok"]:
        item.update({"ok": True, "content": content(saved), "receipt": result["value"]["receipt"]})
    else:
        item.update(without_value(result))
    packets.append(item)

# An owner's accept rules, as accept_rules reads them and decides offers with them.
TEXTS = ["name=rapport-*.txt", "name=Rapport-?.txt,max-bytes=100", "name=*.bin", "name=a b.txt", "name=*", "name=?*",
         "name=ø*.txt", "name=a.b.c", "sha256=" + "AB" * 32, "max-bytes=10", "name=a,name=b", "name=a/b", "name=[a]",
         "navn=a", "name=", "name", "name=a,max-bytes=16384", "name=a,max-bytes=16385", "name=a,max-bytes=00012",
         "name=a,max-bytes=123456", "name=a,max-bytes=-1", "sha256=xyz", "name=" + "a" * 96, "name=" + "a" * 97,
         "name=日本*.txt", "name=a😀"]
RULE_OFFERS = [{"name": name, "size": size, "sha256": ("ab" if name == "abc" else "cd") * 32}
               for name, size in [("rapport-2026.txt", 50), ("Rapport-3.txt", 100), ("Rapport-3.txt", 101),
                                  ("data.bin", 16384), ("a b.txt", 1), ("ø-liste.txt", 5), ("a.b.c", 0), ("abc", 7),
                                  ("日本語.txt", 9)]]
rules = []
for rule_text in TEXTS:
    try:
        rule = accept_rules.parse_rule(rule_text)
    except ValueError as error:
        rules.append({"text": rule_text, "error": str(error)})
        continue
    rules.append({"text": rule_text, "rule": rule,
                  "decisions": [list(accept_rules.decide([rule], offer)) for offer in RULE_OFFERS]})

vectors = {
    "format": 1,
    "edition": "aamio-files %s (Python)" % __version__,
    "limit": files.LIMIT,
    "names": names,
    "offers": offers,
    "offers_from_bytes": offers_from_bytes,
    "controls": controls,
    "frames": frames,
    "packets": packets,
    "rules": {"offers": RULE_OFFERS, "texts": rules},
}
for out in map(Path, sys.argv[2:]):
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(vectors, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    print("wrote %s: %d names, %d offers, %d offers from bytes, %d frames, %d packets, %d rules" % (
        out, len(names), len(offers), len(offers_from_bytes), len(frames), len(packets), len(rules)))

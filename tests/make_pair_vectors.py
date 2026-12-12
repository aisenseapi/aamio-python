"""Makes tests/pair_vectors.json from the reference in this repository: the commitment and the six digits of a pairing,
what each side makes of each step, what is offered, bound, shown and said, and what a new partner's name is.

    python -B tests/make_pair_vectors.py [file to write]

Nothing here is the reference: every expected value comes from aamio.pair and aamio.runtime, read from src beside this
folder. tests/test_pair_vectors.py holds the reference to the file, and aamio-js and aamio-php are tested against
copies of it: test/pair_vectors.json and tests/pair_vectors.json there are this file byte for byte, so after a change
here the file is made again and copied to both.
"""
import json
import sys
from pathlib import Path

checkout = Path(__file__).resolve().parent.parent
target = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else checkout / "tests" / "pair_vectors.json"
sys.path.insert(0, str(checkout / "src"))

from aamio import pair  # noqa: E402
from aamio.crypto import Keys  # noqa: E402
from aamio.runtime import NEW_PARTNER_NAME, PARTNER_NAME_NEW  # noqa: E402

ID = "p0st1d2of3the4poke5x"
OTHER_ID = "an0ther2p0ke3entirely"
FIRST, LAST = sorted([Keys(bytes([4]) * 32).public, Keys(bytes([5]) * 32).public])
THIRD = Keys(bytes([6]) * 32).public
NA, NB, NC = "0a" * 16, "0b" * 16, "0c" * 16
LONG = "1f" * 32


def commitment_cases():
    cases = []
    for about, args in (
        ("the first key starts", (ID, FIRST, LAST, NA)),
        ("the last key starts: the keys change places", (ID, LAST, FIRST, NA)),
        ("another contact", (OTHER_ID, FIRST, LAST, NA)),
        ("another number", (ID, FIRST, LAST, NB)),
        ("a number of 32 bytes", (ID, FIRST, LAST, LONG)),
        ("an id of every kind of character it may have", ("A.z_0:9-", FIRST, LAST, NA)),
        ("an id of one character", ("x", FIRST, LAST, NA)),
    ):
        cases.append({"about": about, "id": args[0], "key_a": args[1], "key_b": args[2], "number_a": args[3], "commitment": pair.pair_commitment(*args)})
    return cases


def code_cases():
    cases = []
    for about, args in (
        ("the first key started", (ID, FIRST, LAST, NA, NB)),
        ("the last key started: other digits", (ID, LAST, FIRST, NA, NB)),
        ("the numbers the other way round", (ID, FIRST, LAST, NB, NA)),
        ("another contact", (OTHER_ID, FIRST, LAST, NA, NB)),
        ("numbers of 32 bytes", (ID, FIRST, LAST, LONG, "2e" * 32)),
        ("the same number from both", (ID, FIRST, LAST, NA, NA)),
    ):
        cases.append({"about": about, "id": args[0], "key_a": args[1], "key_b": args[2], "number_a": args[3], "number_b": args[4], "code": pair.pair_code(*args)})
    # Digits that begin with a nought, and with five of them: found by counting, so the six places are always written.
    for zeros in (1, 2, 5):
        found = next(number for number in ("%032x" % n for n in range(1, 4000000)) if pair.pair_code(ID, FIRST, LAST, NA, number).startswith("0" * zeros)
                     and not pair.pair_code(ID, FIRST, LAST, NA, number).startswith("0" * (zeros + 1)))
        cases.append({"about": "digits that begin with %d nought%s" % (zeros, "" if zeros == 1 else "s"), "id": ID, "key_a": FIRST, "key_b": LAST, "number_a": NA, "number_b": found,
                      "code": pair.pair_code(ID, FIRST, LAST, NA, found)})
    return cases


def stays_cases():
    return [{"about": about, "own": own, "their": their, "stays": pair.pair_stays(own, their)} for about, own, their in (
        ("the key that sorts first stays", FIRST, LAST), ("and the other gives way", LAST, FIRST), ("another pair of keys", THIRD, FIRST), ("and the other way", FIRST, THIRD),
        ("an upper case letter sorts before a lower case one", "B" + FIRST[1:], "a" + FIRST[1:]), ("a digit before a letter", "9" + FIRST[1:], "A" + FIRST[1:]),
        ("a dash before a digit", "-" + FIRST[1:], "0" + FIRST[1:]), ("an underscore after an upper case letter", "_" + FIRST[1:], "Z" + FIRST[1:]),
        ("and before a lower case one", "_" + FIRST[1:], "a" + FIRST[1:]))]


def shape_cases():
    numbers = [("16 bytes", NA, True), ("32 bytes", LONG, True), ("24 bytes", "ab" * 24, True), ("15 bytes", "ab" * 15, False), ("33 bytes", "ab" * 33, False),
               ("half a byte more", "ab" * 16 + "c", False), ("upper case", "AB" * 16, False), ("not hex", "zz" * 16, False), ("empty", "", False),
               ("a line end after it", NA + "\n", False), ("no text", 7, False), ("nothing", None, False), ("a list", [NA], False)]
    ids = [("a post id of the board", "k7rq2m4xw5tbz3yd6ena", True), ("32 hex", "0f" * 16, True), ("every kind of character", "A.z_0:9-", True), ("one character", "x", True),
           ("128 characters", "x" * 128, True), ("129 characters", "x" * 129, False), ("empty", "", False), ("a space", "a b", False), ("a slash", "a/b", False),
           ("a quote", 'a"b', False), ("a letter outside the plain ones", "p\u00f8ke", False), ("a line end after it", "abc\n", False), ("no text", 7, False), ("nothing", None, False)]
    media = [("one", ["lan"], ["lan"]), ("three, in the order given", ["bt", "lan", "earshot-link"], ["bt", "lan", "earshot-link"]), ("none", [], []),
             ("eight", ["m%d" % n for n in range(8)], ["m%d" % n for n in range(8)]), ("nine is no short list", ["m%d" % n for n in range(9)], []),
             ("one twice", ["lan", "lan"], []), ("an address with it", ["lan:192.0.2.7:47474"], []), ("upper case", ["LAN"], []), ("one that is no text", ["lan", 7], []),
             ("an empty one", [""], []), ("33 characters", ["x" * 33], []), ("32 characters", ["x" * 32], ["x" * 32]), ("text, not a list", "lan", []), ("nothing", None, []),
             ("an object", {"medium": "lan"}, []), ("a dash first", ["-lan"], []), ("a digit first", ["2g"], ["2g"])]
    return ([{"about": about, "value": value, "fits": fits} for about, value, fits in numbers], [{"about": about, "value": value, "fits": fits} for about, value, fits in ids],
            [{"about": about, "value": value, "media": pair.pair_media(value)} for about, value, _ in media])


def read_cases():
    commit = pair.pair_commitment(ID, FIRST, LAST, NA)
    given = [
        ("a commitment", {"v": 1, "id": ID, "step": "commit", "commit": commit}),
        ("a number", {"v": 1, "id": ID, "step": "number", "number": NB}),
        ("a reveal", {"v": 1, "id": ID, "step": "reveal", "number": NA}),
        ("a yes with what can be bound", {"v": 1, "id": ID, "step": "yes", "via": ["lan", "bt"]}),
        ("a yes with nothing to bind", {"v": 1, "id": ID, "step": "yes", "via": []}),
        ("a yes that says nothing of it", {"v": 1, "id": ID, "step": "yes"}),
        ("a yes whose media are no short list of them: none are offered", {"v": 1, "id": ID, "step": "yes", "via": ["lan", "lan"]}),
        ("a yes whose media are text", {"v": 1, "id": ID, "step": "yes", "via": "lan"}),
        ("a no", {"v": 1, "id": ID, "step": "no"}),
        ("a no that carries more: the rest is left", {"v": 1, "id": ID, "step": "no", "commit": commit, "number": NA, "via": ["lan"], "note": "x"}),
        ("a commitment that carries a number as well: the number is left", {"v": 1, "id": ID, "step": "commit", "commit": commit, "number": NA}),
        ("the fields in another order", {"commit": commit, "step": "commit", "id": ID, "v": 1}),
        ("no object", "commit"),
        ("a list", [1, ID, "commit"]),
        ("nothing", None),
        ("another version", {"v": 2, "id": ID, "step": "commit", "commit": commit}),
        ("no version", {"id": ID, "step": "commit", "commit": commit}),
        ("the version as text", {"v": "1", "id": ID, "step": "commit", "commit": commit}),
        ("the version as true", {"v": True, "id": ID, "step": "commit", "commit": commit}),
        ("no id", {"v": 1, "step": "commit", "commit": commit}),
        ("an id that is none", {"v": 1, "id": "a b", "step": "commit", "commit": commit}),
        ("an id that is a number", {"v": 1, "id": 7, "step": "commit", "commit": commit}),
        ("no step", {"v": 1, "id": ID}),
        ("a step this version does not know", {"v": 1, "id": ID, "step": "done"}),
        ("a step in a list", {"v": 1, "id": ID, "step": ["commit"]}),
        ("a step in upper case", {"v": 1, "id": ID, "step": "COMMIT", "commit": commit}),
        ("a commitment one character short", {"v": 1, "id": ID, "step": "commit", "commit": commit[:-1]}),
        ("a commitment in upper case", {"v": 1, "id": ID, "step": "commit", "commit": commit.upper()}),
        ("a commit step with no commitment", {"v": 1, "id": ID, "step": "commit"}),
        ("a commit step whose commitment is a number", {"v": 1, "id": ID, "step": "commit", "commit": 7}),
        ("a number of 15 bytes", {"v": 1, "id": ID, "step": "number", "number": "ab" * 15}),
        ("a number step with no number", {"v": 1, "id": ID, "step": "number"}),
        ("a reveal of 33 bytes", {"v": 1, "id": ID, "step": "reveal", "number": "ab" * 33}),
        ("a reveal whose number is a list", {"v": 1, "id": ID, "step": "reveal", "number": [NA]}),
    ]
    cases = []
    for about, data in given:
        message, why = pair.pair_read(data)
        cases.append({"about": about, "data": data, "message": message, "why": why})
    return cases


def states():
    """Every place a pairing can stand, by name: (the pairing, this side's key, the other side's key)."""
    commit_from = lambda a, b, number: {"v": 1, "id": ID, "step": "commit", "commit": pair.pair_commitment(ID, a, b, number)}  # noqa: E731
    found = {"none begun": (None, FIRST, LAST)}
    invited, _ = pair.pair_start(ID, FIRST, LAST, NA)
    found["invited, and this side's key sorts first"] = (invited, FIRST, LAST)
    found["invited, and this side's key sorts last"] = (pair.pair_start(ID, LAST, FIRST, NA)[0], LAST, FIRST)
    asked = pair.pair_take(None, ID, LAST, FIRST, commit_from(FIRST, LAST, NA))[0]
    found["asked"] = (asked, LAST, FIRST)
    joined = pair.pair_join(asked, ID, NB)[0]
    found["joined"] = (joined, LAST, FIRST)
    answered = pair.pair_take(invited, ID, FIRST, LAST, {"v": 1, "id": ID, "step": "number", "number": NB})[0]
    found["answered"] = (answered, FIRST, LAST)
    code_a = pair.pair_reveal(answered, ID, FIRST, LAST)[0]
    found["the code, the one who started"] = (code_a, FIRST, LAST)
    code_b = pair.pair_take(joined, ID, LAST, FIRST, {"v": 1, "id": ID, "step": "reveal", "number": NA})[0]
    found["the code, the one who joined"] = (code_b, LAST, FIRST)
    said_a = pair.pair_confirm(code_a, ID, "kari", ["lan"])[0]
    found["the code, and this side has said yes"] = (said_a, FIRST, LAST)
    heard_b = pair.pair_take(code_b, ID, LAST, FIRST, {"v": 1, "id": ID, "step": "yes", "via": ["lan"]})[0]
    found["the code, and their yes has come"] = (heard_b, LAST, FIRST)
    early = pair.pair_take(joined, ID, LAST, FIRST, {"v": 1, "id": ID, "step": "yes", "via": ["bt"]})[0]
    found["joined, and their yes came before their number"] = (early, LAST, FIRST)
    agreed = pair.pair_confirm(heard_b, ID, "ola", ["lan", "bt"])[0]
    found["agreed"] = (agreed, LAST, FIRST)
    found["done"] = (dict(agreed, state="done", bound="lan"), LAST, FIRST)
    found["over, this side said no"] = (pair.pair_refuse(code_a, ID)[0], FIRST, LAST)
    found["over, they said no"] = (pair.pair_take(code_a, ID, FIRST, LAST, {"v": 1, "id": ID, "step": "no"})[0], FIRST, LAST)
    return found


def messages(own, their):
    """Every step the other side can send, by name."""
    return {
        "the commitment over their number": {"v": 1, "id": ID, "step": "commit", "commit": pair.pair_commitment(ID, their, own, NA)},
        "another commitment": {"v": 1, "id": ID, "step": "commit", "commit": pair.pair_commitment(ID, their, own, NC)},
        "their number": {"v": 1, "id": ID, "step": "number", "number": NB},
        "another number": {"v": 1, "id": ID, "step": "number", "number": NC},
        "the number they locked": {"v": 1, "id": ID, "step": "reveal", "number": NA},
        "a number they did not lock": {"v": 1, "id": ID, "step": "reveal", "number": NC},
        "their yes": {"v": 1, "id": ID, "step": "yes", "via": ["lan"]},
        "their yes with nothing to bind": {"v": 1, "id": ID, "step": "yes", "via": []},
        "their no": {"v": 1, "id": ID, "step": "no"},
    }


def take_cases():
    cases = []
    for state, (held, own, their) in states().items():
        for what, message in messages(own, their).items():
            after, was = pair.pair_take(held, ID, own, their, message)
            cases.append({"about": "%s: %s comes" % (state, what), "pair": held, "id": ID, "own": own, "their": their, "message": message, "after": after, "was": was})
    assert {case["was"] for case in cases} == set(pair.PAIR_TOLD), sorted(set(pair.PAIR_TOLD) - {case["was"] for case in cases})
    return cases


def own_cases():
    held = states()
    invited, message = pair.pair_start(ID, FIRST, LAST, NA)
    start = [{"about": "this side starts", "id": ID, "own": FIRST, "their": LAST, "number": NA, "pair": invited, "message": message}]
    again, message = pair.pair_start(ID, LAST, FIRST, LONG)
    start.append({"about": "the other key starts, with a number of 32 bytes", "id": ID, "own": LAST, "their": FIRST, "number": LONG, "pair": again, "message": message})
    asked = held["asked"][0]
    joined, message = pair.pair_join(asked, ID, NB)
    join = [{"about": "this side joins", "before": asked, "id": ID, "number": NB, "pair": joined, "message": message}]
    answered = held["answered"][0]
    shown, message = pair.pair_reveal(answered, ID, FIRST, LAST)
    reveal = [{"about": "this side shows its number", "before": answered, "id": ID, "own": FIRST, "their": LAST, "pair": shown, "message": message}]
    confirm = []
    for about, name, via in (("the code, the one who started", "kari", ["lan"]), ("the code, the one who joined", "ola", []), ("the code, and their yes has come", "ola", ["lan", "bt"])):
        before = held[about][0]
        after, message = pair.pair_confirm(before, ID, name, via)
        confirm.append({"about": "yes from " + about, "before": before, "id": ID, "name": name, "via": via, "pair": after, "message": message})
    refuse = []
    for about in ("invited, and this side's key sorts first", "asked", "joined", "answered", "the code, the one who started", "the code, and this side has said yes", "agreed"):
        before = held[about][0]
        after, message = pair.pair_refuse(before, ID)
        refuse.append({"about": "no from " + about, "before": before, "id": ID, "pair": after, "message": message})
    return start, join, reveal, confirm, refuse


def kept_cases():
    """What is kept, read again: whether it can be gone on with, what a contact's record holds, and what is due."""
    held = states()
    good = {name: one for name, (one, _, _) in held.items() if one is not None}
    code = good["the code, the one who started"]
    fits = [{"about": name, "pair": one, "fits": pair.is_pair(one)} for name, one in good.items()]
    broken = [
        ("nothing", None), ("text", "invited"), ("a list", [code]), ("a field missing", {field: value for field, value in code.items() if field != "bound"}),
        ("a role there is none of", dict(code, role="c")), ("a state there is none of", dict(code, state="paired")),
        ("invited, in the role of the one who joins", dict(good["invited, and this side's key sorts first"], role="b")),
        ("invited, with no number of its own", dict(good["invited, and this side's key sorts first"], mine=None)),
        ("invited, with a commitment that is none", dict(good["invited, and this side's key sorts first"], commit="ab")),
        ("asked, in the role of the one who starts", dict(good["asked"], role="a")), ("asked, with no commitment", dict(good["asked"], commit=None)),
        ("joined, in the role of the one who starts", dict(good["joined"], role="a")), ("joined, with a number that is none", dict(good["joined"], mine="xyz")),
        ("answered, in the role of the one who joins", dict(good["answered"], role="b")), ("answered, with no number of theirs", dict(good["answered"], theirs=None)),
        ("the code, with no digits", dict(code, code=None)), ("the code, with five digits", dict(code, code="12345")), ("the code, with the digits as a number", dict(code, code=123456)),
        ("the code, with no number of theirs", dict(code, theirs=None)), ("a word of this side's that is neither", dict(code, said="maybe")),
        ("a no of this side's in a pairing that goes on", dict(code, said="no")), ("a word of theirs that is neither", dict(code, heard=True)),
        ("media that are no list", dict(code, via="lan")), ("agreed, with no digits", dict(good["agreed"], code=None)),
        ("a field more than this version writes", dict(code, later="x")), ("done, whatever else it holds", dict(good["done"], mine=None, code=None, commit=None)),
        ("over, whatever else it holds", dict(good["over, they said no"], mine=7, via=None)),
    ]
    fits += [{"about": about, "pair": one, "fits": pair.is_pair(one)} for about, one in broken]
    of = []
    for about, record in (
        ("a contact with no pairing", {"id": ID, "role": "knocker"}), ("a contact whose pairing is nothing", {"id": ID, "pair": None}), ("a pairing that goes on", {"id": ID, "pair": code}),
        ("a pairing that is done", {"id": ID, "pair": good["done"]}), ("a pairing that cannot be read is over", {"id": ID, "pair": dict(code, code=None)}),
        ("text where the pairing goes is over", {"id": ID, "pair": "invited"}), ("an empty object where the pairing goes is over", {"id": ID, "pair": {}}),
        ("no record at all", None), ("a record that is a list", [code]),
    ):
        of.append({"about": about, "record": record, "pair": pair.pair_of(record)})
    following = [{"about": name, "pair": one, "next": pair.pair_next(one)} for name, (one, _, _) in held.items()]
    following.append({"about": "a pairing that could not be read", "pair": pair.pair_of({"pair": "x"}), "next": pair.pair_next(pair.pair_of({"pair": "x"}))})
    again = []
    for name, (one, _, _) in held.items():
        if one is None:
            continue
        for step in (None, "commit", "number", "reveal", "yes", "no"):
            with_out = dict(one, out=None if step is None else {"step": step, "id": None})
            again.append({"about": "%s, and the step written down is %s" % (name, step or "none"), "pair": with_out, "id": ID, "message": pair.pair_message(with_out, ID)})
    again.append({"about": "what cannot be read sends nothing", "pair": {"out": {"step": "commit", "id": None}}, "id": ID, "message": pair.pair_message({"out": {"step": "commit", "id": None}}, ID)})
    again.append({"about": "a step written down as text sends nothing", "pair": dict(code, out="reveal"), "id": ID, "message": pair.pair_message(dict(code, out="reveal"), ID)})
    return fits, of, following, again


def bound_cases():
    offer = []
    for about, role, card_via, here in (
        ("the one who knocked offers what the card named, of what this machine has", "knocker", ["lan:192.0.2.7:47474", "internet"], ["bt", "lan"]),
        ("in the card's order, whatever this machine's is", "knocker", ["bt:00:00:5E:00:53:01", "lan"], ["lan", "bt"]),
        ("a medium the card named alone", "knocker", ["lan"], ["lan"]),
        ("nothing this machine has no transport for", "knocker", ["lan", "bt"], ["earshot-link"]),
        ("never the internet, which needs no binding", "knocker", ["internet"], ["internet", "lan"]),
        ("a card that named nothing", "knocker", [], ["lan"]),
        ("a knock with no card", "knocker", None, ["lan"]),
        ("a medium named twice on a card is offered once", "knocker", ["lan:a", "lan:b"], ["lan"]),
        ("what is no text on the card is passed by", "knocker", [7, "lan"], ["lan"]),
        ("the one who was knocked on offers what this machine has", "answerer", [], ["bt", "lan"]),
        ("whatever a card of its own named", "answerer", ["lan"], ["bt"]),
        ("a machine with no transport offers nothing", "answerer", [], []),
        ("two transports for one medium are one medium", "answerer", [], ["lan", "lan", "bt"]),
        ("what is no medium is passed by", "answerer", [], ["lan", "LAN", 7, "x" * 33]),
        ("never more than eight", "answerer", [], ["m%d" % n for n in range(10)]),
        ("nothing said of this machine", "answerer", [], None),
    ):
        offer.append({"about": about, "role": role, "card_via": card_via, "here": here, "offer": pair.pair_offer(role, card_via, here)})
    chosen = []
    for about, role, via, their_via in (
        ("the first the one who knocked offered that the other has", "knocker", ["bt", "lan"], ["lan", "bt"]),
        ("and the other side reads the two lists the same way", "answerer", ["lan", "bt"], ["bt", "lan"]),
        ("one of them has it and the other has not", "knocker", ["lan"], ["bt"]),
        ("the one who knocked offered nothing", "knocker", [], ["lan"]),
        ("the other one offered nothing", "knocker", ["lan"], []),
        ("their yes said nothing of it", "knocker", ["lan"], None),
        ("an offer of theirs that is no short list of media", "knocker", ["lan"], ["lan", "lan"]),
        ("an offer of this side's that is none", "answerer", "lan", ["lan"]),
        ("the second on the card, when the first is not had", "answerer", ["lan"], ["bt", "lan"]),
    ):
        chosen.append({"about": about, "role": role, "via": via, "their_via": their_via, "chosen": pair.pair_chosen(role, via, their_via)})
    return offer, chosen


def shown_cases():
    view, said = [], []
    for name, (one, _, _) in states().items():
        shown = pair.pair_view(one)
        view.append({"about": name, "pair": one, "view": shown})
        said.append({"about": name, "id": ID, "view": shown, "said": pair.pair_said(ID, shown)})
    done = states()["done"][0]
    for about, one in (("done, and nothing was bound", dict(done, bound=None)), ("over, their number was not the one they locked", dict(done, state="over", why="reveal_mismatch")),
                       ("over, a step came again with other content", dict(done, state="over", why="changed")), ("over, what was kept could not be read", pair.pair_of({"pair": "x"})),
                       ("over, for a reason this version does not know", dict(done, state="over", why="later"))):
        shown = pair.pair_view(one)
        view.append({"about": about, "pair": one, "view": shown})
        said.append({"about": about, "id": ID, "view": shown, "said": pair.pair_said(ID, shown)})
    # How this side's own yes stands changes what is said once it has said it: not reached them yet, or still being sent.
    for name in ("the code, and this side has said yes", "agreed", "the code, the one who started"):
        shown = pair.pair_view(states()[name][0])
        for yes in ("waiting", "sending"):
            said.append({"about": "%s, this side's yes %s" % (name, yes), "id": ID, "view": shown, "yes": yes, "said": pair.pair_said(ID, shown, yes)})
    unreachable = dict(states()["done"][0], state="over", why="unreachable")
    shown = pair.pair_view(unreachable)
    view.append({"about": "over, a step from this side could not be delivered", "pair": unreachable, "view": shown})
    said.append({"about": "over, a step from this side could not be delivered", "id": ID, "view": shown, "said": pair.pair_said(ID, shown)})
    return view, said


def digest_cases():
    """What a step is as one value, for finding its send again: sha256 over the step as it is sent. Each step as the
    function that makes it gives it."""
    invited, commit = pair.pair_start(ID, FIRST, LAST, NA)
    asked = pair.pair_take(None, ID, LAST, FIRST, commit)[0]
    joined, number = pair.pair_join(asked, ID, NB)
    answered = pair.pair_take(invited, ID, FIRST, LAST, number)[0]
    code_a, reveal = pair.pair_reveal(answered, ID, FIRST, LAST)
    yes = pair.pair_confirm(code_a, ID, "kari", ["lan"])[1]
    no = pair.pair_refuse(code_a, ID)[1]
    found = []
    for about, message in (("the commitment", commit), ("the number of the one who joined", number), ("the number shown", reveal), ("a yes", yes), ("a no", no),
                           ("a yes with two media", {"v": 1, "id": ID, "step": "yes", "via": ["lan", "bt"]}),
                           ("an id with a dot, a colon and a dash", {"v": 1, "id": "p.1:a-b_c", "step": "no"})):
        assert isinstance(message, dict), about
        found.append({"about": about, "message": message, "digest": pair.pair_digest(message)})
    return found


def name_cases():
    names = [
        ("three letters", "ola"), ("an upper case letter", "Ola"), ("one letter", "o"), ("one digit", "7"), ("a dash", "arctic-freight"), ("a dot and an underscore", "ola.nordmann_2"),
        ("a letter of the Norwegian alphabet", "K\u00e5re"), ("one first", "\u00c5se"), ("letters of another script", "\u5c71\u7530"), ("a digit of another script", "\u0663"),
        ("32 characters", "x" * 32), ("32 letters that are two bytes each", "\u00e5" * 32), ("33 characters", "x" * 33), ("nothing in it", ""), ("a space", "Ola Nordmann"),
        ("a dash first", "-ola"), ("a dot first", ".ola"), ("an underscore first", "_ola"), ("an exclamation mark", "ola!"), ("a slash", "ola/kari"), ("an apostrophe", "o'hara"),
        ("a line end after it", "ola\n"), ("a tab in it", "ola\tkari"), ("a letter and a mark that joins it, as two characters", "e\u0301"), ("a picture", "\U0001f600"),
        ("a comma", "ola,kari"), ("an at sign", "ola@kari"), ("a colon", "ola:kari"),
    ]
    return [{"about": about, "name": name, "fits": PARTNER_NAME_NEW.fullmatch(name) is not None} for about, name in names]


numbers, ids, media = shape_cases()
start, join, reveal, confirm, refuse = own_cases()
is_pair, of, following, again = kept_cases()
offer, chosen = bound_cases()
view, said = shown_cases()

vectors = {
    "about": ("A pairing as aamio-python makes, reads and shows one: made by tests/make_pair_vectors.py, and the same file byte for byte in aamio-js (test/) and aamio-php (tests/). "
              "The commitment and the six digits are sha256 over a JSON list of plain text with no spaces, as [label, what, id, A's key, B's key, A's number, B's number], and the "
              "digits are the first six bytes of it as a whole number, what is left after a million, written with six places."),
    "label": pair.PAIR_LABEL,
    "version": pair.PAIR_VERSION,
    "steps": list(pair.PAIR_STEPS),
    "states": list(pair.PAIR_STATES),
    "fields": list(pair.PAIR_FIELDS),
    "number_bytes": pair.NUMBER_BYTES,
    "via_most": pair.VIA_MOST,
    "text": pair.PAIR_TEXT,
    "told": pair.PAIR_TOLD,
    "noted": pair.PAIR_NOTED,
    "over": pair.PAIR_OVER,
    "over_other": pair.PAIR_OVER_OTHER,
    "told_waiting": pair.PAIR_TOLD_WAITING,
    "yes": list(pair.PAIR_YES),
    "new_name": NEW_PARTNER_NAME,
    "commitment": commitment_cases(),
    "code": code_cases(),
    "stays": stays_cases(),
    "number": numbers,
    "id": ids,
    "media": media,
    "read": read_cases(),
    "start": start,
    "join": join,
    "reveal": reveal,
    "confirm": confirm,
    "refuse": refuse,
    "take": take_cases(),
    "is_pair": is_pair,
    "of": of,
    "next": following,
    "message": again,
    "offer": offer,
    "chosen": chosen,
    "view": view,
    "said": said,
    "digest": digest_cases(),
    "name": name_cases(),
}

text = json.dumps(vectors, indent=1) + "\n"
assert text.isascii() and json.loads(text) == vectors
assert not any(ord(char) < 32 and char != "\n" or ord(char) == 127 for char in text)
target.write_bytes(text.encode("ascii"))
print("%s: %d bytes; %s" % (target.name, len(text), ", ".join("%s %d" % (name, len(value)) for name, value in vectors.items() if isinstance(value, list) and value and isinstance(value[0], dict))))

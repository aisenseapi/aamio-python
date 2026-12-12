"""Pairing: the last step of a first contact, the one in which two keys in contact become partners, if both owners want.

A contact is two keys that have knocked and answered (contact.py). Neither owner knows yet whose key the other one
is: a card can be copied and shown by somebody else, and whoever stands between two machines can hold a contact with
each of them. Pairing closes that. The two runtimes make a code of six digits that nobody can steer, each owner sees
it, and each says the digits the other side shows. Only when both have said so is the partner written, with the
transport the card named when both machines have one for it.

Three messages inside the contact, and then one from each side:

    commit   A, the one who starts, sends sha256 over its own number, with the contact and both keys
    number   B sends its number
    reveal   A shows its number, and B checks it against the commitment
    yes, no  each owner's word, once the owner has compared the six digits

A's number is locked before B shows its own, and B's is given before A's is known, so neither of them can try
numbers until the digits come out as it wants: whoever stands between gets one chance in a million, once. The
commitment and the code are made over the label, the contact's id and both keys in a fixed order, A's first, so
nothing made for one contact fits another, and the two sides can not count with the keys in different orders.

One attempt for each contact. After it the contact takes no new one, however it ended, and a new attempt needs a new
poke, which the owner sees. When both start at once, the key that sorts first as text stays A, and the other gives
way: it forgets its own number, which nobody saw, and answers as B.

Everything here is a plain function of what it is given, so the three runtimes are held to the same vectors
(tests/pair_vectors.json). The runtime does the rest: it keeps the state with the contact, sends and reads the
messages, asks the owner, and writes the partner.
"""

import hashlib
import json
import re

PAIR_LABEL = "aamio-pair-v1"
PAIR_VERSION = 1
PAIR_STEPS = ("commit", "number", "reveal", "yes", "no")
# invited: we sent the commitment. asked: theirs has come, and we have not joined. joined: we sent our number.
# answered: their number has come, and our reveal is due. code: the digits are known. agreed: both owners said yes.
PAIR_STATES = ("invited", "asked", "joined", "answered", "code", "agreed", "done", "over")
PAIR_FIELDS = ("role", "state", "mine", "theirs", "commit", "code", "said", "heard", "name", "via", "their_via", "out", "why", "bound")
# A number is random and of 16 to 32 bytes, as lowercase hex.
NUMBER_BYTES = 16
NUMBER = re.compile(r"(?:[0-9a-f]{2}){16,32}")
COMMITMENT = re.compile(r"[0-9a-f]{64}")
CODE = re.compile(r"[0-9]{6}")
# The contacts that can pair: those whose id is plain enough to be hashed the same by every runtime and by a device
# that builds the text by hand. A post id of the board is 20 characters of a-z and 2-7.
PAIR_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
MEDIUM = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
VIA_MOST = 8
# What goes beside the data, for a reader whose aamio is from before pairing and shows the message as it is.
PAIR_TEXT = "A step in aamio's pairing (aamio poke pair), which the runtime reads. It asks nothing of whoever reads this."


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def is_pair_id(value):
    return isinstance(value, str) and PAIR_ID.fullmatch(value) is not None


def is_pair_number(value):
    return isinstance(value, str) and NUMBER.fullmatch(value) is not None


def _is_commitment(value):
    return isinstance(value, str) and COMMITMENT.fullmatch(value) is not None


def pair_commitment(contact_id, key_a, key_b, number_a):
    """What A sends first: sha256 over the label, what it is, the contact, A's key, B's key and A's number, as lowercase hex."""
    return hashlib.sha256(_canonical([PAIR_LABEL, "commit", contact_id, key_a, key_b, number_a])).hexdigest()


def pair_code(contact_id, key_a, key_b, number_a, number_b):
    """The six digits both sides show: from sha256 over the label, what it is, the contact, A's key, B's key, A's number
    and B's number, always in that order. The first six bytes as a whole number, and what is left of it after a million."""
    digest = hashlib.sha256(_canonical([PAIR_LABEL, "code", contact_id, key_a, key_b, number_a, number_b])).digest()
    return "%06d" % (int.from_bytes(digest[:6], "big") % 1000000)


def pair_stays(own_key, their_key):
    """Whether this side stays A when both started at once: the key that sorts first as text does."""
    return own_key < their_key


def pair_media(value):
    """The media in a yes, in the order given, or [] for anything that is not a short list of them, each once."""
    if not isinstance(value, list) or len(value) > VIA_MOST:
        return []
    if any(not isinstance(one, str) or MEDIUM.fullmatch(one) is None for one in value) or len(set(value)) != len(value):
        return []
    return list(value)


def pair_read(data):
    """(message, None) for the aamio_pair of a message when it is a step this version reads, else (None, why not).

    A message is {"v": 1, "id": the contact, "step": ...} and what the step carries: commit, number, or via."""
    if not isinstance(data, dict):
        return None, "not_an_object"
    version = data.get("v")
    # 1 and 1.0 are the same number in every runtime, and true is no number.
    if type(version) not in (int, float) or version != PAIR_VERSION:
        return None, "not_this_version"
    if not is_pair_id(data.get("id")):
        return None, "invalid_id"
    step = data.get("step")
    if not isinstance(step, str) or step not in PAIR_STEPS:
        return None, "invalid_step"
    message = {"v": PAIR_VERSION, "id": data["id"], "step": step}
    if step == "commit":
        if not _is_commitment(data.get("commit")):
            return None, "invalid_commit"
        message["commit"] = data["commit"]
    elif step in ("number", "reveal"):
        if not is_pair_number(data.get("number")):
            return None, "invalid_number"
        message["number"] = data["number"]
    elif step == "yes":
        message["via"] = pair_media(data.get("via"))
    return message, None


def _pair(role, state, **held):
    """A pairing as it is kept with its contact, its fields in the order every runtime writes them."""
    pair = {"role": role, "state": state, "mine": None, "theirs": None, "commit": None, "code": None, "said": None, "heard": None, "name": None,
            "via": [], "their_via": None, "out": None, "why": None, "bound": None}
    pair.update(held)
    return pair


def is_pair(pair):
    """Whether what a contact holds as its pairing is one this version can go on with: every field there, and what
    its state needs of them."""
    if not isinstance(pair, dict) or pair.get("role") not in ("a", "b") or pair.get("state") not in PAIR_STATES or any(field not in pair for field in PAIR_FIELDS):
        return False
    state, role = pair["state"], pair["role"]
    if state in ("done", "over"):
        return True
    if pair["said"] not in (None, "yes") or pair["heard"] not in (None, "yes") or not isinstance(pair["via"], list):
        return False
    if state == "asked":
        return role == "b" and _is_commitment(pair["commit"])
    if not is_pair_number(pair["mine"]) or not _is_commitment(pair["commit"]):
        return False
    if state == "invited":
        return role == "a"
    if state == "joined":
        return role == "b"
    if not is_pair_number(pair["theirs"]):
        return False
    if state == "answered":
        return role == "a"
    return isinstance(pair["code"], str) and CODE.fullmatch(pair["code"]) is not None


def pair_of(record):
    """The pairing a contact holds: None when none was begun, the pairing when it can be gone on with, and one that
    is over when what is there cannot be read. A contact has one attempt, and a record that broke does not give it
    another."""
    held = record.get("pair") if isinstance(record, dict) else None
    if held is None:
        return None
    return held if is_pair(held) else _pair("b", "over", why="unreadable")


def _over(pair, why, **held):
    return dict(pair, state="over", why=why, **held)


# ------------------------------------------------------------------------------------------------ what this side does

def pair_start(contact_id, own_key, their_key, number):
    """(the pairing, the message) when this side starts: it is A, and its number is locked in the commitment."""
    commit = pair_commitment(contact_id, own_key, their_key, number)
    return _pair("a", "invited", mine=number, commit=commit), {"v": PAIR_VERSION, "id": contact_id, "step": "commit", "commit": commit}


def pair_join(pair, contact_id, number):
    """(the pairing, the message) when this side joins theirs: it is B, and gives its number."""
    return dict(pair, state="joined", mine=number), {"v": PAIR_VERSION, "id": contact_id, "step": "number", "number": number}


def pair_reveal(pair, contact_id, own_key, their_key):
    """(the pairing, the message) when A has their number: it shows its own, and knows the code."""
    code = pair_code(contact_id, own_key, their_key, pair["mine"], pair["theirs"])
    return dict(pair, state="code", code=code), {"v": PAIR_VERSION, "id": contact_id, "step": "reveal", "number": pair["mine"]}


def pair_confirm(pair, contact_id, name, via):
    """(the pairing, the message) when this owner has said the digits the other side shows, and they are these.

    name is what the partner is to be called here, and via the media this side can bind, in order."""
    agreed = pair["heard"] == "yes"
    return (dict(pair, state="agreed" if agreed else "code", said="yes", name=name, via=list(via)),
            {"v": PAIR_VERSION, "id": contact_id, "step": "yes", "via": list(via)})


def pair_refuse(pair, contact_id):
    """(the pairing, the message) when this owner says no: it is over, and the other side is told."""
    return _over(pair, "refused_here", said="no"), {"v": PAIR_VERSION, "id": contact_id, "step": "no"}


def pair_message(pair, contact_id):
    """The message of the step this side sent last, made again from what is kept, or None when there is none to send
    again: for a step that was written down and never left. A pairing that is over sends its no again and nothing
    else, and one that is done sends nothing."""
    out = pair["out"] if is_pair(pair) else None
    step = out.get("step") if isinstance(out, dict) else None
    if step == "no":
        return {"v": PAIR_VERSION, "id": contact_id, "step": "no"} if pair["said"] == "no" else None
    if step is None or pair["state"] in ("done", "over"):
        return None
    if step == "commit" and pair["role"] == "a":
        return {"v": PAIR_VERSION, "id": contact_id, "step": "commit", "commit": pair["commit"]}
    if step == ("number" if pair["role"] == "b" else "reveal") and is_pair_number(pair["mine"]):
        return {"v": PAIR_VERSION, "id": contact_id, "step": step, "number": pair["mine"]}
    if step == "yes" and pair["said"] == "yes":
        return {"v": PAIR_VERSION, "id": contact_id, "step": "yes", "via": pair_media(pair["via"])}
    return None


def pair_next(pair):
    """What aamio poke pair does for a contact as it stands: start, join, reveal, show, finish, or wait, done, over.

    pair is what pair_of gave: None, or a pairing that can be gone on with or is over."""
    if pair is None:
        return "start"
    state = pair["state"]
    if state == "asked":
        return "join"
    if state == "answered":
        return "reveal"
    if state == "code":
        return "show" if pair["said"] is None else "wait"
    if state == "agreed":
        return "finish"
    if state in ("done", "over"):
        return state
    return "wait"


# ---------------------------------------------------------------------------------------------- what the other one sent

def pair_take(pair, contact_id, own_key, their_key, message):
    """(the pairing after a step from the other side, what it was).

    pair is what pair_of gave, and message one pair_read let through, from the key this contact is with. What it was:
    asked, gave_way, kept, answered, code, heard_yes, agreed, refused, mismatch, changed, same, unexpected or over.
    Only refused, mismatch and changed end a pairing; same, unexpected, kept and over change nothing."""
    step = message["step"]
    if pair is not None and pair["state"] in ("done", "over"):
        return pair, "over"
    if step == "commit":
        if pair is None:
            return _pair("b", "asked", commit=message["commit"]), "asked"
        if pair["role"] == "a":
            if pair["state"] != "invited":
                return pair, "unexpected"
            if pair_stays(own_key, their_key):
                return pair, "kept"
            return _pair("b", "asked", commit=message["commit"]), "gave_way"
        return (pair, "same") if message["commit"] == pair["commit"] else (_over(pair, "changed"), "changed")
    if pair is None:
        return pair, "unexpected"
    if step == "no":
        return _over(pair, "refused_there", heard="no"), "refused"
    if step == "number":
        if pair["role"] != "a":
            return pair, "unexpected"
        if pair["state"] == "invited":
            return dict(pair, state="answered", theirs=message["number"]), "answered"
        return (pair, "same") if message["number"] == pair["theirs"] else (_over(pair, "changed"), "changed")
    if step == "reveal":
        if pair["role"] != "b" or pair["state"] == "asked":
            return pair, "unexpected"
        if pair["state"] == "joined":
            if pair_commitment(contact_id, their_key, own_key, message["number"]) != pair["commit"]:
                return _over(pair, "reveal_mismatch"), "mismatch"
            code = pair_code(contact_id, their_key, own_key, message["number"], pair["mine"])
            return dict(pair, state="code", theirs=message["number"], code=code), "code"
        return (pair, "same") if message["number"] == pair["theirs"] else (_over(pair, "changed"), "changed")
    # yes: only once this side's number is out, since before that the other side can have no code to say yes to.
    if pair["state"] not in ("joined", "code", "agreed") or (pair["role"] == "a" and pair["state"] == "joined"):
        return pair, "unexpected"
    if pair["heard"] == "yes":
        return pair, "same"
    heard = dict(pair, heard="yes", their_via=list(message.get("via") or []))
    if pair["state"] == "code" and pair["said"] == "yes":
        return dict(heard, state="agreed"), "agreed"
    return heard, "heard_yes"


# ------------------------------------------------------------------------------------------------- what is bound, shown

def pair_offer(role, card_via, media_here):
    """The media this side can bind, as it says them with its yes.

    The one who knocked offers what the card named, in the card's order, of what this machine has a transport for. The
    one who was knocked on does not know which card it was, and offers what this machine has."""
    here = [one for one in media_here or [] if isinstance(one, str) and MEDIUM.fullmatch(one)]
    if role == "knocker":
        named = [entry.split(":", 1)[0] for entry in card_via or [] if isinstance(entry, str)]
        wanted = [medium for medium in named if medium != "internet" and medium in here]
    else:
        wanted = here
    offered = []
    for medium in wanted:
        if medium not in offered:
            offered.append(medium)
    return offered[:VIA_MOST]


def pair_chosen(role, via, their_via):
    """The medium both bind, or None for the internet alone: the first the one who knocked offered that the other has.

    role is this side's in the contact, knocker or answerer, so both sides read the two lists the same way."""
    ours, theirs = pair_media(via), pair_media(their_via)
    knocker, answerer = (ours, theirs) if role == "knocker" else (theirs, ours)
    return next((medium for medium in knocker if medium in answerer), None)


def pair_view(pair):
    """A pairing as its owner is shown it, or None for none. The code is there while it is to be compared, and not after."""
    if pair is None:
        return None
    state = pair["state"]
    return {"state": state, "started_by": "you" if pair["role"] == "a" else "them",
            "code": pair["code"] if state in ("code", "agreed") else None,
            "you": pair["said"], "they": pair["heard"], "name": pair["name"], "bound": pair["bound"], "why": pair["why"]}


# ------------------------------------------------------------------------------------------------------ what is said

# What a step from the other side was, in words for whoever reads the message it came in.
PAIR_TOLD = {
    "asked": "They ask to become partners. aamio poke pair %(id)s joins, and nothing is sent before you do.",
    "gave_way": "Both of you asked at once, and this side gives way: aamio poke pair %(id)s joins theirs.",
    "kept": "Both of you asked at once, and their side gives way. Nothing is to be done until their number comes.",
    "answered": "They joined. aamio poke pair %(id)s shows the six digits.",
    "code": "The six digits are ready: aamio poke pair %(id)s shows them.",
    "heard_yes": "They say the six digits are the same on both sides. Your word is still to be said: aamio poke pair %(id)s says where it stands.",
    "agreed": "Both of you have said yes. The partner is written as this read ends.",
    "refused": "They said no, so the pairing is over and nobody is added. This contact takes no new one: a new pairing needs a new poke.",
    "mismatch": "The number they showed is not the one they locked at the start, so the pairing is over and nobody is added. This contact takes no new one.",
    "changed": "They sent a step again with other content than the first time, so the pairing is over and nobody is added. This contact takes no new one.",
    "same": "This step came before, and changes nothing.",
    "unexpected": "This step cannot follow where the pairing stands here, so it changes nothing.",
    "over": "The pairing with this contact is over, so this changes nothing.",
}
# The steps the owner is told of in attention as well, and under which word.
PAIR_NOTED = {"asked": "pair_asked", "gave_way": "pair_asked", "answered": "pair_step", "code": "pair_step", "heard_yes": "pair_step",
              "refused": "pair_over", "mismatch": "pair_over", "changed": "pair_over"}
PAIR_OVER = {
    "refused_here": "You said no, so the pairing is over and nobody was added. This contact takes no new one: a new pairing needs a new poke.",
    "refused_there": "They said no, so the pairing is over and nobody was added. This contact takes no new one: a new pairing needs a new poke.",
    "reveal_mismatch": "The number they showed is not the one they locked at the start, so the pairing is over and nobody was added. This contact takes no new one: a new pairing needs a new poke.",
    "changed": "They sent a step again with other content than the first time, so the pairing is over and nobody was added. This contact takes no new one: a new pairing needs a new poke.",
    "unreadable": "What this home kept of the pairing cannot be read, so it is over and nobody was added. This contact takes no new one: a new pairing needs a new poke.",
    "unreachable": "A step from this side could not be delivered: the other side's reply address refused it, so the pairing is over and nobody was added. "
                   "This contact takes no new one: a new pairing needs a new poke.",
}
PAIR_OVER_OTHER = "The pairing is over, and nobody was added. This contact takes no new one: a new pairing needs a new poke."
# What a read says of their yes when this side's own yes has not reached them yet: nothing is written until it has.
PAIR_TOLD_WAITING = "Both of you have said yes, and yours has not reached them yet: aamio poke pair %(id)s sends it again, and the partner is written when it has."
# How this side's own yes stands, for pair_said: gone, not gone yet, or still being sent with the proof of work its inbox asks for.
PAIR_YES = ("left", "waiting", "sending")


def pair_digest(message):
    """What a step is, as one value: sha256 over the step as it is sent, for finding the send of the same step again."""
    return hashlib.sha256(_canonical(message)).hexdigest()


def pair_said(contact_id, view, yes="left"):
    """Where a pairing stands and what comes next, in words for its owner. view is what pair_view gave, or None.

    yes is how this side's own yes stands, once it has said it: left (or not said), waiting when it has not reached
    them, and sending while the proof of work their inbox asks for is still being done here."""
    if view is None:
        return "No pairing has begun with this contact. aamio poke pair %s asks them." % contact_id
    state, name = view["state"], view["name"]
    if state == "invited":
        return "You asked to become partners. Nothing more happens until they join: a read brings their number in, and aamio poke pair %s then shows the six digits." % contact_id
    if state == "asked":
        return "They ask to become partners, and nothing is sent before you join: aamio poke pair %s." % contact_id
    if state == "joined":
        return "You joined. A read brings their number in, and aamio poke pair %s then shows the six digits." % contact_id
    if state == "answered":
        return "Their number has come: aamio poke pair %s shows the six digits." % contact_id
    if state == "code" and view["you"] == "yes" and yes == "waiting":
        return "You have said yes, and it has not reached them yet: aamio poke pair %s sends it again. When it has, and their yes has come, %s is written as your partner." % (contact_id, name)
    if state == "code" and view["you"] == "yes" and yes == "sending":
        return "You have said yes, and it is still being sent, with the proof of work their inbox asks for. When it has gone and their yes has come, %s is written as your partner." % name
    if state == "code" and view["you"] == "yes":
        return "You have said yes. When their yes has come, which a read brings in, %s is written as your partner." % name
    if state == "code":
        return ("This side shows %s. Get the six digits the other side shows by a way you trust, side by side or read aloud, and never in a message through this contact. "
                "When they are the same: aamio poke pair %s --code DIGITS --name NAME, with their digits and the name you want them under. "
                "When they differ, somebody may stand between you: aamio poke pair %s --no ends it, and nobody is added." % (view["code"], contact_id, contact_id))
    if state == "agreed" and yes == "waiting":
        return "Both of you have said yes, and yours has not reached them yet: aamio poke pair %s sends it again, and %s is written as your partner when it has." % (contact_id, name)
    if state == "agreed" and yes == "sending":
        return "Both of you have said yes, and yours is still being sent, with the proof of work their inbox asks for: %s is written as your partner when it has gone." % name
    if state == "agreed":
        return "Both of you have said yes, and %s is written as your partner at the next read, or at aamio poke pair %s." % (name, contact_id)
    if state == "done":
        bound = (", bound to %s: messages to them go over it, and aamio transport unbind takes that back" % view["bound"]) if view["bound"] else ""
        return "%s is your partner now, in the address book%s. The contact ends at its time, and the partner stays." % (name, bound)
    return PAIR_OVER.get(view["why"], PAIR_OVER_OTHER)

"""A poke as a contact invitation: who asks, where, and where an answer goes, read from the post as it is.

A poke is the same thing whoever is at either end: a person who wants to reach a friend, an agent that wants to reach
its owner, a device that tells another one something, two services. Nothing on the wire says which, and nothing new
goes on the wire: a poke is a need on the board, signed with the sender's key, that carries the sender's reply inbox
(w) in its signed body, tagged poke.<prefix> on the open board or in a scope, or any need in a scope the receiver
marked as a door. This module turns what the listener kept of such a post into one contact object, keys the one first
answer each invitation gets, so that it is sent once whatever happens around it (a second call, a restart, a lost
response, another model taking over), and says who may make that answer.

The contact object is a view of the post, not a proof of its own. The board checked the signature when the post was
made; a list does not carry the signature or the signed bytes, so nothing here claims offline verification. A
signature names a key, never a person, and a reply inbox named by the sender is where an answer goes, not a promise
about who reads it.
"""

import hashlib
import json
import math
import re

from .knock import reach_of as lan_reach
from .pair import pair_of, pair_view

CONTACT_VERSION = 1
# The first answer a wake round makes on the owner's behalf is short, by the owner's policy for automatic work. A
# person's or an agent's own answer, on the command line or over the local MCP server, is held to what an inbox takes,
# as every message is, and the conversation after the first answer is ordinary messages.
WORKER_ANSWER_MAX = 500
W = re.compile(r"[A-Za-z0-9_-]{8,128}\Z")
PREFIX = re.compile(r"[a-f0-9]{8}\Z")
# The kinds of place a poke comes from, told by the place's address and never by its local name. These are the places a
# wake may handle; a poke heard on the local network came through lan as well, which no wake handles (step 4 of first
# contact), and is said as such.
KINDS = ("open", "scope", "door")
ORIGIN_KINDS = KINDS + ("lan",)
# Said when the client posts a poke without words: the board asks for a title and a text.
DEFAULT_TITLE = "Contact request"
DEFAULT_TEXT = "I would like to get in touch."


class ContactAuthority:
    """What lets this home make the one first answer to a poke: its owner's own action, or a wake round's grant.

    Made by the owner's own code and never from an argument a model or the network gives. owner() is a person or an
    agent answering through this home's command line or its local MCP server: no wake and no model are needed, and the
    words are held to what an inbox takes. worker() is a wake round the owner set up, made by that round once it has
    checked its grant: check(post_id, record) is called before anything is looked up, again with the kept poke before
    the answer is made, and once more just before the bytes leave, after any proof of work, and raises when the round
    may not answer that poke from where it came any more. Its words are held to the worker's limit, checked here and
    not only in a tool's schema.
    """

    def __init__(self, kind, wake_id=None, check=None, text_max=None):
        if kind == "owner":
            if wake_id is not None or check is not None or text_max is not None:
                raise ValueError("the owner's own answer has no wake, no grant and no worker's limit")
        elif kind == "worker":
            if not isinstance(wake_id, str) or not wake_id or not callable(check) or type(text_max) is not int or text_max < 1:
                raise ValueError("a wake round's answer needs its wake, the check of its grant and a limit on its words")
        else:
            raise ValueError("an answer to a poke is the owner's own or a wake round's")
        self.kind = kind
        self.wake_id = wake_id
        self.check = check
        self.text_max = text_max

    @classmethod
    def owner(cls):
        return cls("owner")

    @classmethod
    def worker(cls, wake_id, check, text_max=WORKER_ANSWER_MAX):
        return cls("worker", wake_id, check, text_max)

    def admit(self, post_id, record=None):
        """Raises when this authority may not answer the poke; the owner's own may always try."""
        if self.check is not None:
            self.check(post_id, record)


def reply_address(value):
    """The w of a post when it looks like an inbox address, else None."""
    return value if isinstance(value, str) and W.fullmatch(value) else None


def listed_at(at, where, post):
    """The places of where a post was listed in that can have listed it, as indexes into where.

    Never a place other than the scope the post's own signed body names: a post that names a scope is not believed
    from the open board or from another scope, and one whose scope field is not an address is believed nowhere. One
    that names none is believed where it was read, as a service from before scopes lists it."""
    if "scope" in post and not isinstance(post.get("scope"), str):
        return []
    claimed = post.get("scope")
    keep = []
    for index in at:
        if type(index) is not int or not 0 <= index < len(where):
            continue
        if claimed is not None and claimed != where[index].get("address"):
            continue
        keep.append(index)
    return keep


def origin_kind(source):
    """open, scope or door for one place the listener read: by its address, never by its local name.

    A scope a person named "open" is still a scope."""
    if source.get("address") is None:
        return "open"
    return "door" if source.get("door") else "scope"


def origins_of(at, where, tags, own_tag):
    """Where a poke for this key was found, as kinds with the scope's own address: places the post was listed in
    that make it a poke, the open board or a scope with the exact tag, or a door with or without it."""
    origins = []
    for index in at:
        if type(index) is not int or not 0 <= index < len(where):
            continue
        source = where[index]
        if not (source.get("door") or own_tag in tags):
            continue
        origin = {"kind": origin_kind(source), "name": source.get("place"), "address": source.get("address")}
        if origin not in origins:
            origins.append(origin)
    return origins


def origin_kinds(record):
    """The kinds of places a kept poke came from. A poke kept before 0.7.9 has no origins: None, never a guess."""
    origins = record.get("origins")
    if not isinstance(origins, list) or not origins:
        return None
    kinds = {one.get("kind") for one in origins if isinstance(one, dict) and one.get("kind") in ORIGIN_KINDS}
    return kinds or None


def admitted(record, places):
    """None when the places a wake handles cover where this poke came from, else why not.

    places are kinds: open, scope, door. A poke kept before 0.7.9 has no origins and is not admitted, since where it
    came from cannot be checked."""
    kinds = origin_kinds(record)
    if kinds is None:
        return "where it came from was not kept, so the places this wake handles cannot be checked"
    if not kinds & set(places):
        return "it came through %s, and this wake handles %s" % (" and ".join(sorted(kinds)), ", ".join(places))
    return None


def contact_view(record, *, own_prefix, partner, full):
    """The contact object of one kept poke, as the receiver is told of it.

    partner is the name the receiver's own address book gives the sender's key, or None. In the first notice of a key
    that is not in the address book there is no key, no inbox and no words: what it is, from what prefix, where it
    came, and whether it can be answered. full adds them."""
    prefix = None
    try:
        from .crypto import is_key, key_hash
        # A key that is no key has no prefix, in all three runtimes: what a lenient decoder made of other text was
        # hashed here, and no two libraries make the same bytes of it.
        prefix = key_hash(record["key"])[:8] if is_key(record["key"]) else None
    except Exception:
        prefix = None
    origins = [one for one in record.get("origins") or [] if isinstance(one, dict)]
    tags = record.get("tags") or []
    # A poke heard on the local network came through a door as well: the card it knocked on was made for one.
    door_only = bool(origins) and all(one.get("kind") in ("door", "lan") for one in origins) and ("poke." + own_prefix) not in tags
    w = reply_address(record.get("w"))
    reach = lan_reach(record.get("reach")) if w is None else None
    sender = {"hash_prefix": prefix, "relationship": "partner" if partner else "stranger"}
    if partner:
        # From the receiver's own address book, which the receiver trusts; never a name the sender gave itself.
        sender["name"] = partner
    contact = {
        "version": CONTACT_VERSION,
        "type": "contact_invitation",
        "sender": sender,
        "recipient": {"mode": "door"} if door_only else {"mode": "tag", "prefix": own_prefix},
        "reply": {"available": True} if w else {"available": True, "over": "lan"} if reach else {"available": False, "reason": "contact_metadata_missing"},
        "origins": [{"kind": one.get("kind"), "name": one.get("name")} for one in origins],
        "expires_at": record.get("expire_at"),
        "content_trust": "untrusted",
    }
    if full:
        contact["sender"]["key"] = record.get("key")
        if w:
            contact["reply"].update(w=w, seal_to=record.get("key"))
        elif reach:
            contact["reply"].update(reach=reach, seal_to=record.get("key"))
        contact["origins"] = [{"kind": one.get("kind"), "name": one.get("name"), "address": one.get("address")} for one in origins]
    if partner or full:
        contact["introduction"] = {"title": record.get("title", ""), "text": record.get("text", "")}
    return contact


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def action_key(owner_hash, board_base, post_id):
    """The one first answer of this home to this invitation on this board: the same key whichever person, model or
    process makes it, and after a restart."""
    return "cr-" + hashlib.sha256(_canonical(["aamio-contact-reply-v1", owner_hash, board_base, post_id])).hexdigest()


def answered_posts(outbox, effects):
    """The pokes this home has a first answer to, by post id: the entries of the outbox and the marks of forgotten
    ones. A count of what is unanswered looks here as well as under the key of the action, as an answer itself does."""
    return {row["post_id"] for rows in (outbox, effects) for row in rows.values()
            if isinstance(row, dict) and row.get("action_kind") == "contact_reply"
            and isinstance(row.get("post_id"), str)}


def text_digest(text):
    """sha256 over the exact UTF-8 bytes of an answer's words, with nothing normalized."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fingerprint(record, text):
    """What the first answer was: to which invitation, which key, which inbox, from which place, with which words."""
    scopes = sorted({one.get("address") for one in record.get("origins") or [] if isinstance(one, dict) and one.get("address")})
    return hashlib.sha256(_canonical({"post_id": record.get("id"), "sender_key": record.get("key"), "reply_w": record.get("w"),
                                      "scope_addresses": scopes, "text": text})).hexdigest()


# ------------------------------------------------------------------------------------------------------ the contact
# Two keys that have knocked and answered, and how they reach each other, for at most an hour. It is held by the one
# who knocks from the moment the poke is sent, and by the one who is knocked on from the moment its owner's first
# answer has left. Receiving a poke, or listening for them, holds nothing. A contact is never a partner: it is not in
# the address book, and when its time is over nothing is left of it.
#
# The time is counted on the machine's steady clock, which no one sets, so a contact does not need the right date. It
# is written down in the home, since on the command line every command is a process of its own, and a record is held
# to the start of the machine it was made in: another start, or clocks that do not fit each other, and it is over.
CONTACT_TTL = 3600
CONTACTS_MOST = 8
# How far the calendar clock and the steady clock may have gone apart since the record was made, in seconds, before
# the record is taken to be from another start of the machine or from before the clock was set.
CONTACT_SLACK = 60
CONTACT_ROLES = ("knocker", "answerer")
CONTACT_FIELDS = ("id", "role", "key", "expect", "w", "lan", "pending_lan", "via", "name", "card", "made_at", "steady", "boot", "ttl")


def _number(value):
    return type(value) in (int, float) and value == value and value not in (float("inf"), float("-inf"))


def contact_record(post_id, role, *, wall, steady, boot, key=None, expect=None, w=None, lan=None, pending_lan=None, via=None, name=None, card=False, ttl=CONTACT_TTL):
    """The record of a contact as it is written down, its fields in the order every runtime writes them.

    post_id is the poke the two met over, and the contact's name in both homes. key is the other one's public key,
    or None while the one who knocked does not know it yet; expect is who may answer then: {"key": K} when a card or
    the address book named the key, {"prefix": P} when the poke was for a prefix, None through a door without a card.
    w is the other one's reply address at the service, and lan where the other one is reached on the local network,
    lan:IP:PORT, when the two met there (step 4 of first contact). pending_lan is where a poke sent on the local network
    went, the place its answer comes from, while the one who knocked waits for it: it becomes lan when the answer
    comes. via is what a card said of how its owner is reached, and is never a route by itself.

    The steady clock is kept as it was read, to its last digit. Rounded to a thousandth it was rounded up half of the
    time, which put the record half a millisecond ahead of the clock that made it: asked in that instant the contact
    had no time left, and poke send said so of the contact it had just made (found by the exchange between the three
    command lines on 12 December 2026, which runs on the machine's own clocks)."""
    return {"id": post_id, "role": role, "key": key, "expect": expect, "w": w, "lan": lan, "pending_lan": pending_lan, "via": list(via or []), "name": name, "card": bool(card),
            "made_at": int(wall), "steady": float(steady), "boot": boot if isinstance(boot, str) and boot else None,
            "ttl": max(1, min(int(ttl), CONTACT_TTL))}


def contact_left(record, wall, steady, boot):
    """The seconds a contact has left, or 0 when it is over or cannot be told: in doubt it is over.

    wall, steady and boot are the calendar clock, the steady clock and the name of this start of the machine as the
    reader has them now; boot is None where the machine gives none."""
    if not isinstance(record, dict) or not isinstance(record.get("id"), str) or not record["id"] or record.get("role") not in CONTACT_ROLES:
        return 0
    made, then, ttl = record.get("made_at"), record.get("steady"), record.get("ttl")
    if type(made) is not int or not _number(then) or type(ttl) is not int or not 1 <= ttl <= CONTACT_TTL or not _number(wall) or not _number(steady):
        return 0
    if isinstance(record.get("boot"), str) and isinstance(boot, str) and record["boot"] != boot:
        return 0
    age = steady - then
    if not 0 <= age < ttl:
        return 0
    if abs((wall - made) - age) > CONTACT_SLACK:
        return 0
    return ttl - age


def contact_fits(record, key):
    """None when an answer signed by key is the answer this knocker's contact waits for or has, else why it is not."""
    if not isinstance(record, dict) or record.get("role") != "knocker":
        return "no contact of a poke sent from here"
    held = record.get("key")
    expect = record.get("expect") if isinstance(record.get("expect"), dict) else None
    if isinstance(held, str) and held:
        return None if key == held else "it is signed by another key than the one this contact is with"
    if expect is None:
        return None
    if isinstance(expect.get("key"), str):
        return None if key == expect["key"] else "it is signed by another key than the one the poke was for"
    if isinstance(expect.get("prefix"), str):
        try:
            from .crypto import is_key, key_hash
            prefix = key_hash(key)[:8] if is_key(key) else None
        except Exception:
            prefix = None
        return None if prefix == expect["prefix"] else "it is signed by a key with another prefix than the one the poke was for"
    return "what the poke was for was not kept"


def contact_summary(record, left):
    """A contact as its owner is shown it: who, how they are reached, and how many seconds are left."""
    key = record.get("key") if isinstance(record.get("key"), str) and record.get("key") else None
    expect = record.get("expect") if isinstance(record.get("expect"), dict) else {}
    prefix = None
    try:
        from .crypto import is_key, key_hash
        prefix = key_hash(key)[:8] if key is not None and is_key(key) else None
    except Exception:
        prefix = None
    if prefix is None and isinstance(expect.get("prefix"), str):
        prefix = expect["prefix"]
    w = reply_address(record.get("w"))
    # Reached on the local network, where the two met there: a contact with a key is open with either.
    lan = lan_reach(record.get("lan"))
    shown = {"id": record.get("id"), "role": record.get("role"), "state": "open" if key is not None and (w is not None or lan is not None) else "waiting",
             "hash_prefix": prefix, "key": key, "w": w, "lan": lan, "via": [one for one in record.get("via") or [] if isinstance(one, str)],
             "card": record.get("card") is True, "ends_in": int(math.ceil(left))}
    # A pairing begun with the contact, as pair.py shows one: there only when one was begun.
    pairing = pair_view(pair_of(record))
    if pairing is not None:
        shown["pair"] = pairing
    return shown


CARD_REFUSALS = {
    "invalid_card": ("invalid_card", "that is no card this version reads, so nothing was posted. A card is the line that starts aamio:scope/, as aamio scope card makes it "
                                     "and aamio-earshot and aamio-qrcast give it"),
    "unverified": ("card_unverified", "a card is knocked on with its proof beside it, the line that starts aamio:card-proof/1/, which says that the key on the card made "
                                      "the card; without it nothing was posted. With a write address alone: aamio scope add NAME --address ADDRESS, then aamio poke send --door NAME"),
    "invalid_proof": ("card_invalid_proof", "the proof does not fit the card, so nothing was posted: the card was changed on the way, or the proof is another card's"),
    "expired": ("card_expired", "the card is no longer good, so nothing was posted: a card has an end, since anyone can show a copy of it until then. Ask for a new one"),
}


def card_knock(card, proof, now, own_key):
    """What a poke sent with a card goes by: the door's write address, the key that made the card, the tag the poke
    carries for that key, and how the card says its owner is reached.

    Only a signed card that fits its proof and has not ended is knocked on, so the key the answer must come from is
    known before anything is posted. A CodedValueError says why not: invalid_card, card_unverified, card_invalid_proof,
    card_expired, or invalid_poke for this home's own card. now None leaves the card's end to the machine that made it."""
    from . import cards
    from .crypto import key_hash
    from .errors import CodedValueError
    status = cards.check(card, proof, now)
    if status != "verified":
        raise CodedValueError(*CARD_REFUSALS[status])
    held = cards.read(card)
    key = held["key"]
    if key == own_key:
        raise CodedValueError("invalid_poke", "that is this home's own card, so nothing was posted")
    prefix = key_hash(key)[:8]
    return {"address": held["address"], "key": key, "hash_prefix": prefix, "tag": "poke." + prefix, "via": list(held.get("via") or []),
            "name": held["name"], "expires_at": held["expires_at"]}

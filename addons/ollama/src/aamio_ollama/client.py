"""The side that asks: one question to a model partner, and its answer.

The question goes with a fresh id, and again under the same id every `every` seconds until the answer comes or the
wait is over. Asking again is safe: the partner answers a question once, and the same id gets the answer already made.
An answer is taken only from the partner's own key and only under this question's id, so a copy that comes twice, or an
answer to an earlier question, is never taken for this one.
"""

import time

from aamio.crypto import is_key
from aamio.errors import code_of

from . import protocol


def ask(rt, partner, question, request_id=None, wait=120, every=45, log=None, clock=time.monotonic):
    """The answer as a dict (id, kind, code, text, re, sha256, via, asked, asked_as, other_messages), or None after wait
    seconds.

    asked_as lists the sha256 of each ask that went, so re can be checked against them. other_messages counts what else
    read handed over meanwhile: the asking home should be one that has nothing else to read, since what read hands over
    here is not read again elsewhere.
    """
    log = log or (lambda line: None)
    found = rt.partner_by_key(partner) if is_key(str(partner)) else rt.partner_by_name(partner)
    if found is None:
        raise ValueError("%s is not a partner in this home: aamio partner add NAME KEY first" % partner)
    request_id = request_id or protocol.new_id()
    if not protocol.ID.fullmatch(request_id):
        raise ValueError("an id is 32 lowercase hex characters")
    deadline = clock() + wait
    next_ask = clock()
    asked = []
    others = 0
    while True:
        if clock() >= next_ask:
            try:
                sent = rt.send(found["key"], question, data=protocol.ask_data(request_id))
                asked.append(sent.get("sha256"))
                log("asked %s as %s (%s)" % (found["name"], request_id, sent.get("status") or "stored"))
            except Exception as error:
                # The partner out of reach now is no reason to stop waiting: the question goes again at the next turn.
                log("the question did not go (%s); it is asked again in %d s" % (code_of(error), every))
            next_ask = clock() + every
        left = deadline - clock()
        if left <= 0:
            return None
        for entry in rt.read(wait=max(1, min(5, int(left)))):
            reply = protocol.parse_reply(entry, found["key"], request_id)
            if reply is not None:
                reply.update(asked=len(asked), asked_as=asked, other_messages=others)
                return reply
            others += 1

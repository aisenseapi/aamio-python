"""Inbox readiness is a rendezvous, not permission to transfer or a storage receipt."""
from collections import deque
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from aamio_files import transfer as api

KEY = "test-peer"
ADDR = "a"*20
OTHER = "b"*20


def offer(version=3):
    data = dict(kind="offer", v=version, id="1"*32, sha256="4"*64, name="test.bin", size=16384)
    if version == 3:
        data.update(provider="aisense", size=16777216)
    return data


def entry(frame, seq=21, reply=ADDR, **overrides):
    raw = dict(seq=seq, signed=True, encrypted=True, verified=True, from_key=KEY,
               body=dict(data=dict(files=frame), reply_to=reply))
    return {**raw, **overrides}


def staged(items):
    link = object.__new__(api.Link)
    link.pending = deque(items)
    link.readers = [SimpleNamespace(floor=20, instance=1, channel=SimpleNamespace(w="c"*20))]
    link.runtime = Mock(peers={})
    link.checkpoint = "test"
    link.fixed_address = None
    link.address = ADDR
    link.held_by_others = set()
    link.partner = "peer"
    link.key = KEY
    link.send = Mock()
    link.keep_inbox = Mock()
    link.follows_inbox = False
    link.read_batch = Mock(side_effect=api.TimedOut("empty"))
    link.timeout = 10
    return link


class Ready(unittest.TestCase):
    def test_strict_credential_and_shape_checks(self):
        for v in (1, 3):
            item = offer(v)
            for kind in ("ready", "ready_request"):
                agreement = item if kind == "ready" else None
                signal = api.response(kind, item)
                def parse(raw):
                    return api.frame_of(raw, KEY, (kind,), agreement)
                self.assertEqual(parse(entry(signal)), signal)
                for bad in (dict(from_key="somebody"), dict(signed=False), dict(verified=False),
                            dict(encrypted=False), dict(replay=True), dict(replay_unknown=True)):
                    self.assertIsNone(parse(entry(signal, **bad)))
                for bad in (dict(v=True), dict(v=2), dict(provider="aisense"), dict(name="wrong"),
                            dict(id=None), dict(id="F"*32), dict(sha256="0"*63), dict(sha256=[])):
                    self.assertIsNone(parse(entry({**signal, **bad})))
                self.assertIsNone(api.frame_of(entry(signal), KEY, ("accept","saved"), item))

    def test_wrong_or_stale_ready_never_changes_route(self):
        for v in (1, 3):
            f=offer(v)
            ok=api.response("ready", f)
            bad=[entry(ok,seq=20),entry(ok,seq=True),entry(ok,reply=OTHER),entry(dict(ok,v=4-v)),
                 entry(dict(ok,id="2"*32)),entry(dict(ok,sha256="7"*64))]
            link=staged(bad)
            with self.assertRaises(api.TimedOut):
                link.wait(("ready",),1,f)
            link.runtime._bind_settled.assert_not_called()
            link.send.assert_not_called()

    def test_the_offer_taken_is_the_one_asked_for_last(self):
        """A sender that starts again asks with a new id and is answered in place of the one that went away: until the
        review of 1 January 2027 the first request held the receive for the rest of its wait."""
        for v in (1,3):
            f=offer(v)
            probe=api.response("ready_request", f)
            again=dict(f,id="f"*32)
            link=staged([entry(probe,seq=20),                               # from before the receive started
                         entry(probe,seq=22),                               # answered
                         entry(dict(f,size=-1),seq=23),                     # no offer at all: passed over without a word
                         entry(api.response("ready_request",again),seq=24), # the sender started again, and takes over
                         entry(f,seq=25),                                   # the offer of the one that went away
                         entry(probe,seq=26,reply=OTHER),                   # the first again, now from another address
                         entry(f,seq=27,reply=OTHER)])                      # and its offer is the one taken
            link.enable_ready()
            with redirect_stdout(io.StringIO()) as said:
                self.assertEqual(link.wait(("offer",),5),f)
            self.assertEqual([call.args[0] for call in link.send.call_args_list],
                             [api.response("ready",f),api.response("ready",again),api.response("decline",f),api.response("ready",f)])
            self.assertIn("came without a ready request",said.getvalue())
            link.runtime.save_json.assert_called_once()
            self.assertEqual(link.runtime.save_json.call_args.args[1]["seq"],27)
            self.assertEqual(link.address,OTHER)

    def test_an_offer_may_name_another_reply_address_than_its_request(self):
        """The sender's own inbox can be renewed between its request and its offer. The id is random and sealed to this
        key, so the offer is the one asked for whatever address it names."""
        f=offer()
        link=staged([entry(api.response("ready_request",f),seq=21),entry(f,seq=22,reply=OTHER)])
        link.enable_ready()
        self.assertEqual(link.wait(("offer",),5),f)
        self.assertEqual(link.address,OTHER)
        link.send.assert_called_once_with(api.response("ready",f))

    def test_an_offer_nobody_asked_for_is_declined_and_the_wait_goes_on(self):
        """The partner sends without --ready, or with an aamio-files from before 0.6: it is told at once, and so is the
        owner here. Until the review of 1 January 2027 both waited out their time without a word."""
        for v in (1,3):
            f=offer(v)
            link=staged([entry(dict(f,id="%032x" % n),seq=21+n,reply=OTHER) for n in range(5)])
            link.enable_ready()
            with redirect_stdout(io.StringIO()) as said, self.assertRaises(api.TimedOut):
                link.wait(("offer",),1)
            # Told of the first three, at the address each offer named, and that address is not made this link's.
            self.assertEqual([call.args[0] for call in link.send.call_args_list],
                             [api.response("decline",dict(f,id="%032x" % n)) for n in range(api.READY_DECLINES)])
            self.assertEqual(said.getvalue().count("Declined an offer from peer that came without a ready request"),api.READY_DECLINES)
            self.assertEqual(link.address,ADDR)
            link.runtime._bind_settled.assert_not_called()
            link.runtime.save_json.assert_not_called()

    def test_a_decline_that_cannot_be_sent_does_not_end_the_receive(self):
        f=offer()
        link=staged([entry(f,seq=21),entry(api.response("ready_request",f),seq=22),entry(f,seq=23)])
        link.send=Mock(side_effect=[OSError("no route"),None])
        link.enable_ready()
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(link.wait(("offer",),5),f)
        self.assertIn("was not told of it",errors.getvalue())

    def test_an_inbox_renewed_during_the_wait_takes_the_handshake(self):
        """The review of 1 January 2027: the reader of a renewed inbox had no floor, every ready frame there was passed
        over, and a receive whose inbox was renewed answered nobody for the rest of its wait."""
        f=offer()
        for sending in (False,True):
            link=staged([])
            link.follows_inbox=True
            renewed=SimpleNamespace(w="d"*20,after=0,instance=None)
            link.runtime.ensure_inbox=Mock(return_value=renewed)
            link.keep_inbox=lambda: api.Link.keep_inbox(link)
            frames=[api.response("ready",f)] if sending else [api.response("ready_request",f),f]
            def batch(end):
                reader=link.readers[-1]
                self.assertIs(reader.channel,renewed)
                self.assertEqual(reader.floor,0)
                link.pending.extend(dict(entry(frame,seq=n+1),_reader=reader) for n,frame in enumerate(frames))
                link.read_batch=Mock(side_effect=api.TimedOut("empty"))
                return "messages"
            link.read_batch=batch
            with redirect_stderr(io.StringIO()):
                if sending:
                    self.assertEqual(link.wait(("ready",),5,f),api.response("ready",f))
                else:
                    link.enable_ready()
                    self.assertEqual(link.wait(("offer",),5),f)
            self.assertEqual(len(link.readers),2)

    def clocked(self,link,script):
        """Runs what is given with a clock the script moves: each read sets the time and hands over its messages."""
        now=[0.0]
        def batch(end):
            at,items=script.pop(0)
            now[0]=at
            link.pending.extend(items)
            return "messages" if items else "empty"
        link.read_batch=batch
        return patch.multiple(api.time,monotonic=lambda: now[0],sleep=lambda seconds: None)

    def test_an_answer_holds_the_receive_for_the_offer(self):
        """A receiver that answered in the last second of its wait was gone when the offer came, and both ended
        without knowing (the review of 1 January 2027). Having answered, it waits ten seconds more, for the offer only."""
        f=offer()
        request=api.response("ready_request",f)
        link=staged([])
        link.enable_ready()
        with self.clocked(link,[(1.5,[entry(request,seq=21)]),               # asked half a second before the wait of 2 s ends
                                (4.0,[]),                                    # the wait asked for is over
                                (6.0,[entry(dict(request,id="2"*32),seq=22)]),  # nobody new is answered now
                                (8.0,[entry(f,seq=23)])]):                   # the offer, 6.5 s after the answer
            self.assertEqual(link.wait(("offer",),2),f)
        link.send.assert_called_once_with(api.response("ready",f))
        link=staged([])
        link.enable_ready()
        with self.clocked(link,[(1.5,[entry(request,seq=21)]),(11.4,[]),(11.6,[entry(f,seq=22)])]), self.assertRaises(api.TimedOut):
            link.wait(("offer",),2)
        link.runtime.save_json.assert_not_called()

    def test_without_a_request_the_wait_is_the_one_asked_for(self):
        link=staged([])
        link.enable_ready()
        with self.clocked(link,[(1.0,[]),(2.5,[entry(api.response("ready_request",offer()),seq=21)])]), self.assertRaises(api.TimedOut):
            link.wait(("offer",),2)
        link.send.assert_not_called()

    def test_the_sender_asks_again_soon_and_then_more_seldom(self):
        """A partner that starts a moment after the sender is asked again after one second, not five, and never later
        than every fifth second."""
        for seconds,asked in ((180,[0,1,3,5,10,15,20,25]),(9,[0,1,3,5]),(2,[0,1])):
            link=staged([])
            link.start_fresh=Mock()
            now,times=[0.0],[]
            link.send=lambda frame: times.append(now[0])
            def wait(kinds,left,agreement):
                now[0]+=left
                raise api.TimedOut("nothing")
            link.wait=wait
            with patch.object(api.time,"monotonic",lambda: now[0]), self.assertRaises(api.NotReady) as stopped:
                link.await_ready(offer(),seconds)
            self.assertEqual(times,asked)
            self.assertEqual(now[0],min(seconds,api.READY_WINDOW))
            self.assertIn(f"within {min(seconds,api.READY_WINDOW)} s",str(stopped.exception))
            self.assertIn("No file offer was sent",str(stopped.exception))

    def test_held_reply_address_is_not_rebound(self):
        f=offer()
        link=staged([entry(api.response("ready_request",f)),entry(f)])
        link.runtime.peers[ADDR]="other"
        link.enable_ready()
        with self.assertRaises(api.TimedOut):
            link.wait(("offer",),1)
        link.runtime._bind_settled.assert_not_called()
        link.send.assert_not_called()

    def test_bounded_responses(self):
        f=offer()
        link=staged([entry(api.response("ready_request", f),seq=s) for s in range(21,40)])
        link.enable_ready()
        with self.assertRaises(api.TimedOut):
            link.wait(("offer",),2)
        self.assertEqual(link.send.call_count,api.READY_ANSWERS)
        # And however many times the partner starts again, one receive answers a bounded number of times.
        link=staged([entry(api.response("ready_request",dict(f,id="%032x" % s)),seq=s) for s in range(21,61)])
        link.enable_ready()
        with self.assertRaises(api.TimedOut):
            link.wait(("offer",),2)
        self.assertEqual(link.send.call_count,api.READY_TOTAL)

    def test_no_freshness_without_real_count(self):
        for value in (None,True,-1,"20"):
            link=staged([])
            link.readers[0].floor=None
            link.ask=Mock(return_value=(200,{"count":value}))
            link.ended=Mock(return_value=None)
            with self.assertRaises(api.TransferError):
                link.await_ready(offer(),20)
            link.send.assert_not_called()

    def test_a_service_that_does_not_answer_ends_the_send_before_anything_is_sent(self):
        """The count of the inbox never came, so nobody was asked and nothing offered: no ready signal, with code 2."""
        link=staged([])
        link.ask=Mock(return_value=None)
        with patch.object(api.time,"sleep",lambda seconds: None), self.assertRaises(api.NotReady) as stopped:
            link.await_ready(offer(),0.2)
        self.assertIn("Timed out waiting for aamio to answer. No file offer was sent",str(stopped.exception))
        link.send.assert_not_called()

    def test_no_fallback_when_receiver_has_no_support(self):
        link=staged([])
        link.start_fresh=Mock()
        link.wait=Mock(side_effect=api.TimedOut("old client"))
        with self.assertRaises(api.NotReady):
            link.await_ready(offer(),180)
        self.assertTrue(issubclass(api.NotReady,api.Refused))
        self.assertEqual(link.send.call_count,len(api.READY_GAPS)+1)
        for call in link.send.call_args_list:
            self.assertEqual(call.args[0],api.response("ready_request",offer()))
        self.assertFalse(hasattr(link,"_ready_deadline"))

    def test_late_ready_does_not_allow_an_offer(self):
        link=staged([])
        link.start_fresh=Mock()
        link.wait=Mock(return_value=api.response("ready",offer()))
        with patch.object(api.time,"monotonic",side_effect=[0.,0.,0.,31.]):
            with self.assertRaises(api.Refused):
                link.await_ready(offer(),180)
        link.send.assert_called_once_with(api.response("ready_request",offer()))

    def test_old_receiver_ignores_new_controls(self):
        f=offer(1)
        link=staged([entry(api.response("ready_request",f)),entry(f)])
        self.assertEqual(link.wait(("offer",),5),f)
        link.send.assert_not_called()


if __name__=="__main__":
    unittest.main()

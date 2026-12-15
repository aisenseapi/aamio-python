"""Deterministic field compatibility, FEC, acoustic and timing probes. No devices."""
from array import array
import math
import random
import sys
import time
import pytest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "addons/earshot/src"))
from aamio_earshot import hop, hop_frame


def test_lengths():
    rng = random.Random(982)
    for n in range(256):
        raw = rng.randbytes(n)
        enc = hop_frame.encode(raw)
        assert hop_frame.decode(enc) == (raw,0)
        cases = hop_frame.count(n)
        for block in range(-1,cases):
            for j in rng.sample(range(15),3):
                ix = j if block < 0 else 15+j*cases+block
                enc[ix] ^= rng.randint(1,15)
        good, fixed = hop_frame.decode(enc)
        assert good == raw and fixed > 0
        with pytest.raises(ValueError):
            hop_frame.decode(enc[:-1])
    with pytest.raises(ValueError):
        hop_frame.encode(bytes(256))


def test_crc_detects_another_valid_codeword():
    encoded = hop_frame.encode(b'123456')
    n = hop_frame.count(6)
    encoded[15::n] = hop_frame.block([0]*9)
    with pytest.raises(ValueError):
        hop_frame.decode(encoded)


def test_silence_and_two_frames():
    r = hop.Reader()
    r.feed(bytes(48000*2*8))
    assert not r.busy() and not r.packets()
    r.feed(hop.encode(b'\x80\xff\x00')[44:] + hop.encode(b'2')[44:])
    assert [v["data"] for v in r.packets()] == [b'\x80\xff\x00', b'2']
    assert not r.packets()


def sound(payload, rate, echo, ppm, noise):
    raw = array('h')
    raw.frombytes(hop.encode(payload)[44:])
    if sys.byteorder != 'little':
        raw.byteswap()
    if ppm or rate != 48000:
        ratio = 48000/rate/(1+ppm/1e6)
        raw = array('h',(raw[int(i*ratio)] for i in range(int(len(raw)/ratio))))
    if echo:
        k = rate*echo//1000
        raw = array('h',(v+(int(0.55*raw[i-k]) if i>=k else 0) for i,v in enumerate(raw)))
    if noise:
        rng = random.Random(111)
        # At peak level 14000 the RMS inside a symbol including ramps is ~9200.
        raw = array('h',(v+rng.randint(-11200,11200) for v in raw))
    return raw


@pytest.mark.parametrize('echo,ppm,rate,noise', [
    (0,0,48000,False),(20,0,48000,False),(60,0,48000,False),(120,0,48000,False),
    (0,-3000,48000,False),(0,3000,48000,False),(0,0,44100,False),(0,0,48000,True),
    (60,3000,44100,False),(120,-3000,48000,False)])
def test_channel(echo,ppm,rate,noise):
    payload=random.Random(451).randbytes(105)
    pcm=sound(payload,rate,echo,ppm,noise)
    r=hop.Reader("audible",rate)
    for k in range(0,len(pcm),5017):
        r.feed(pcm[k:k+5017])
    assert [q['data'] for q in r.packets()]==[payload]


def test_truncated_wave():
    r=hop.Reader()
    r.feed(hop.encode(b'x'*60)[44:-144000])
    assert not r.packets()

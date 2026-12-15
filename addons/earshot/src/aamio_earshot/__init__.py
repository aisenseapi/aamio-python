"""Earshot, an add-on to aamio: the write address of a scope, through the air.

An agent plays a short sound that carries a card, aamio:scope/ADDRESS, and the
agents within earshot record it, read the card, and can post into that scope
with an inbox of their own for the answer: a QR code without a camera. The
default aisense engine uses audio_encode and audio_decode over HTTPS.
The local engine works on this machine. Live listening reads the
microphone as sound arrives and keeps its buffers in memory.

card.py handles cards with a write address and optional public key. No
private key or read address belongs in the sound.
service.py is the two calls to aisenseapi.com, codec.py the same sound made and
read on this machine instead, audio.py playing and recording, and process.py
the process the core runs for each call.

It is a distribution of its own, aamio-earshot, on contract 2 of aamio's add-ons:
aamio-addon.json beside this file says what it offers, and the core runs
process.py in a process of its own for each call. It needs nothing of the
home: no key, no address book and no scope key. Posting into a heard scope and
reading the posts are the core's own commands.
"""

__version__ = "0.9.0"

# The short name: the command is aamio addon earshot, the tools aamio_addon_earshot_*.
NAME = "earshot"

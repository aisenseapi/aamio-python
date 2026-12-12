"""aamio-discovery: a signed card over the local network, one UDP datagram each, and the cards heard there for a while.

An add-on on contract 2 of aamio's add-ons. The core makes and signs a card with aamio scope card, and this add-on
sends it, card and proof in one datagram, to an address or to the broadcast address of the network, and hears the
cards others send. It carries text and nothing else: it holds no key, writes nothing to the home, and a card heard is
untrusted input, given back with what its proof says of it, as aamio-earshot and aamio-qrcast give a card back.

    aamio addon discovery announce CARD PROOF --source IP (--to IP | --broadcast CIDR)
    aamio addon discovery listen --bind IP [--seconds N] [--broadcast CIDR]

Only private, loopback and link-local IPv4. A socket is bound to one address, never to all of them, and never shared
with another program, so two listeners cannot divide what comes. A broadcast goes to the broadcast address of the
network the owner names as an address with its prefix, never to one guessed from the last number of an address.
"""

NAME = "discovery"
__version__ = "0.4.0"

# aamio-discovery

A signed aamio card over the local network. `announce` sends a card and its proof, as `aamio scope card` makes them,
in one UDP datagram to one machine or to the broadcast address of the network, and `listen` hears the cards others
send there for a while. It is the third way a card travels, beside sound (aamio-earshot) and a QR code
(aamio-qrcast), and the card is the same in all three.

The add-on carries text and nothing else. The core makes and signs the card with this home's key, and the add-on never
holds a key, never writes to the home, and announces nothing by itself. A card heard is untrusted input: anyone on the
network can send one, and a copy of a card can be sent by anyone until it ends. It comes back with what its proof
says of it, `verified` when the proof fits it, which says that whoever holds the key on the card made it, and nothing
of whose key that is.

It is an add-on on contract 2 of aamio's add-ons: a manifest the core reads without running it, and a process of its
own per call.

## Install

```powershell
pip install aamio-discovery
aamio addon enable discovery
```

## The flow

A card goes with this add-on alone. On the machine whose owner gives out a door:

```powershell
aamio scope new hall
aamio poke door hall
aamio scope card hall
aamio addon discovery announce CARD PROOF --broadcast 192.168.1.20/24 --repeat 3
```

CARD and PROOF are the two values `scope card` gave. On a machine in the same room, on the same network, while the card
is sent:

```powershell
aamio addon discovery listen --bind 192.168.1.31 --broadcast 192.168.1.31/24 --seconds 20
```

Every command here uses the home aamio uses by itself. With another one each of them takes `--home HOME`, `addon enable`
too: an add-on is enabled in one home, and runs only there.

A card heard with a proof that fits it says in `knock` how whoever made it is knocked on, with `aamio poke send --card`
and `--proof`, to a core that knocks on a signed card. A card heard after its end, within the two minutes a clock may be
behind, is shown without it, since a poke sent with it is turned down.
A core whose owner says its clock cannot be trusted says so in the request. A card with a place on the local network
is then shown and offered whatever this machine's clock says of its end: the machine that made it checks a poke sent
with it there, and the advice sends it there, with `--over lan`, on the command line also when the card was heard over
MCP. A card with no place there goes through the board, where its end is judged by this clock, so one that has ended
by it is shown with no advice but to set the clock.

## A poke on the local network

The card above names no place on the local network, so a poke sent with it goes through the board. A poke that goes on
the local network with no service between, and the sealed answer to it, also need aamio-lan, on both machines and
enabled in the same home as this add-on:

```powershell
pip install aamio-lan
aamio addon enable lan
```

The owner of the door then makes the card with its place there, and announces that card and its proof as above:

```powershell
aamio scope card hall --via lan
```

Without aamio-lan enabled in the home this is refused, `medium_not_here`. Once the card is heard, the owner of the door
listens for pokes:

```powershell
aamio poke hear --bind 192.168.1.20 --seconds 20
```

The other machine knocks while that listens, and then reads until the answer has come:

```powershell
aamio poke send --card CARD --proof PROOF --over lan
aamio read --wait 25
```

`--over lan` has to be said: without it the poke goes through the board, also to a card that was heard on the local
network, and the advice in `knock` leaves it out unless the clock is said to be untrusted. The owner of the door answers
with `aamio poke answer ID --text TEXT`, with the id `poke hear` gave, while the other machine reads: the answer goes
over aamio-lan, which reaches a machine only while aamio runs there, and a read waits 25 seconds at most, so it is run
again until the answer has come. The two are then in contact for up to an hour, and `aamio poke pair ID` makes them
partners, as the README of aamio says.

## Addresses

Only numeric private, loopback and link-local IPv4 addresses are used: never a name to resolve, `0.0.0.0`, a multicast
or a public address. A listening is bound to one address of this machine and its port, 47475 unless `--port` says
otherwise, and never shared with another program, so two listeners on one machine cannot divide what comes.

`--broadcast` is this machine's address on the network with the network's prefix, as `192.168.1.20/24`. The datagram
goes to that network's broadcast address, and a listening hears what is sent there as well. The broadcast address is
always the one the prefix gives, never one guessed from the last number of an address: `192.168.1.127` is the
broadcast address of a /25 and an ordinary machine on a /24. Where a broadcast does not reach, as on many guest
networks, `--to` sends to one machine's address instead, or the card goes as sound, as a QR code or as text.

A datagram goes without a receipt and can be lost. `--repeat` sends it up to 10 times, `--interval` seconds apart. The
last one has to go within the time a call is given, 85 of its 90 seconds, or none goes (`too_long`). When the system
stops sending partway, the answer says how many went (`partial_send`), since one that went may be heard; `not_sent`
says that none did.

## Commands

    aamio addon discovery announce CARD PROOF (--to IP [--source IP] | --broadcast IP/PREFIX) [--port PORT] [--repeat N] [--interval SECONDS]
    aamio addon discovery listen --bind IP [--broadcast IP/PREFIX] [--port PORT] [--seconds N]
    aamio addon discovery knock KNOCK --to IP [--port PORT] [--repeat N] [--interval SECONDS]

Over MCP: `aamio_addon_discovery_announce` and `aamio_addon_discovery_listen`. `knock` is on the command line only, and
`aamio poke send --card CARD --proof PROOF --over lan` calls it for you.

Exit codes: 0 sent or heard, 3 nothing heard, 5 the network could not be used, 2 invalid.

## What a datagram is

`AC1`, a newline, the card, a newline and its proof, all of it ASCII: at most 238 bytes. A listener passes over and
counts anything else, a datagram larger than 4096 bytes, one from an address that is not private, loopback or
link-local, and a card that ended more than two minutes ago unless the core says its clock cannot be trusted, and keeps at most 64 datagrams per listening.

A poke on the local network is `AK1`, a newline, its body, a newline and its signature, made and signed by the core with
`aamio poke send --over lan`: at most 2048 bytes of UTF-8. This add-on sends it as it is and checks nothing in it but
its start, its size and that it is text, and `listen` gives the ones it hears under `knocks`, as text and once each, for
`aamio poke hear` to check and take in, each with `heard_after_ms`, the milliseconds from the start of the listening to
when it was first heard: a core whose clock is not trusted counts the poke's time from it. It holds no key and writes
nothing to the home.

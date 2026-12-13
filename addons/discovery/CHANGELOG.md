# Changelog

aamio-discovery, the add-on. Dates are the day the version was committed; it is
tagged on release, and the two are the same day. Every entry says what changed
for somebody using it.

## 0.4.0 - 2026-12-13

- **0.4.0, the first release.** `announce` sends a signed card and its proof, as `aamio scope card` makes them, in one
  UDP datagram to one machine (`--to`) or to the broadcast address of the network (`--broadcast`, this machine's
  address with the network's prefix), and `listen` hears the cards others send for 10 seconds, or 1 to 60, each with
  what its proof says of it and, to a core that knocks on a signed card, how whoever made it is knocked on. On contract
  2 of aamio's add-ons, with the MCP tools `aamio_addon_discovery_announce` and `aamio_addon_discovery_listen`. Only
  numeric private, loopback and link-local IPv4, a listening bound to one address and never shared, and the broadcast
  address always the one the prefix gives. The card is the one aamio-earshot and aamio-qrcast carry, held to the same
  vectors. The versions 0.1.0 to 0.3.0 were a pilot that was never released, with formats of its own that this one
  does not read.
- `knock` sends a poke for the local network, as `aamio poke send --over lan` makes and signs it, to one machine, on the
  command line only, and `listen` gives the pokes it hears under `knocks`, as text, for `aamio poke hear` to check and
  take in. It needs aamio 0.7.10, the Node runtime or aamio-php of the same day, or later.
- A send that stops partway says how many datagrams went (`partial_send`, or `not_sent` when none did), datagrams that
  would still wait their turn when the call's time is up are refused before the first one goes (`too_long`), and a card
  heard after its end is shown without a way to knock on it.
- A core that says its clock cannot be trusted, with `clock` in what a request says of aamio, gets a card with a place
  on the local network shown and offered whatever this machine's clock says of its end, with `--over lan` in the advice,
  and no card passed over for its end. One with no place there goes through the board, where this clock judges its end,
  and is judged so here as well.
- `listen` gives, for each poke it hears, when it was first heard, as `heard_after_ms` from the start of the listening,
  and over MCP the advice for such a card names the command line, since a poke on the local network goes from there
  only.

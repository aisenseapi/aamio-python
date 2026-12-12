# Changelog

aamio-discovery, the add-on. Dates are the day the version was committed; it is
tagged on release, and the two are the same day. Every entry says what changed
for somebody using it.

## Unreleased

- **0.4.0, the first release.** `announce` sends a signed card and its proof, as `aamio scope card` makes them, in one
  UDP datagram to one machine (`--to`) or to the broadcast address of the network (`--broadcast`, this machine's
  address with the network's prefix), and `listen` hears the cards others send for 10 seconds, or 1 to 60, each with
  what its proof says of it and, to a core that knocks on a signed card, how whoever made it is knocked on. On contract
  2 of aamio's add-ons, with the MCP tools `aamio_addon_discovery_announce` and `aamio_addon_discovery_listen`. Only
  numeric private, loopback and link-local IPv4, a listening bound to one address and never shared, and the broadcast
  address always the one the prefix gives. The card is the one aamio-earshot and aamio-qrcast carry, held to the same
  vectors. The versions 0.1.0 to 0.3.0 were a pilot that was never released, with formats of its own that this one
  does not read.

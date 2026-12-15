"""Receive a single Earshot card from local audio. Never call a remote decoder."""

from . import card, codec, stream


class Listener:
    """Keep the first well-formed card. Hop sends its proof later on the same band.

    Progress contains no microphone input or address. Only the final result may
    contain a verified card. Do not pair a new card with an earlier signature.
    A card counts as expired card.SKEW seconds after its time, as when a recording
    is decoded: the two clocks need not agree to the second.
    """

    def __init__(self, mode, clock, progress, skew=card.SKEW, *, method="fsk"):
        self.method = method
        self.mode = mode
        self.clock = clock
        self.progress = progress
        self.skew = skew
        self.readers = {}
        self.rate = None
        self.packet = None
        self.expires = None
        self.expired_seen = False
        self.proof = None
        self.above = None
        self.end = None
        self.other = False

    def feed(self, rate, samples):
        if self.rate is None:
            self.rate = rate
            bands = codec.MODES if self.mode == "auto" else (self.mode, codec.band_after(self.mode))
            if self.method == "hop":
                from . import hop
                self.readers = {"audible": hop.Reader("audible", rate)}
            elif self.method == "fsk":
                self.readers = {band: stream.Reader(band, rate) for band in bands if band}
            else:
                from . import method_rx
                self.readers = {band: method_rx.Reader(band, rate, self.method) for band in bands if band}
            self.progress("listening")
        if rate != self.rate:
            raise ValueError("sample rate changed during capture")
        events = []
        for band, reader in self.readers.items():
            reader.feed(samples)
            events.extend((pkt["end"], band, pkt) for pkt in reader.packets())
        for _, band, packet in sorted(events, key=lambda e: e[0]):
            if self.accept(band, packet):
                return True
        if self.packet is not None:
            if self.expired(self.clock()):
                return True
            self.readers = {self.above: self.readers[self.above]}
        return False

    def expired(self, now):
        # A clock adjustment on device close cannot bring back an expired card.
        if self.expires is not None and now > self.expires + self.skew:
            self.expired_seen = True
        return self.expired_seen

    def accept(self, band, packet):
        # The hop modem can also carry larger, non-card payloads.
        if self.method == "hop" and len(packet["data"]) > card.MAX_BYTES:
            self.other = True
            return False
        try:
            text = packet["data"].decode("ascii")
        except UnicodeDecodeError:
            self.other = True
            return False
        if self.packet is None:
            if self.mode not in ("auto", band):
                return False
            try:
                found = card.read(text)
            except card.NotUnderstood:
                self.other = True
                return False
            protocol = codec.PROTOCOL if self.method == "fsk" else "aisense-audio-" + self.method + "-v1"
            if self.method == "hop":
                protocol = "aamio-hop-v1"
            self.packet = {"text": text, "mode": band, "protocol": protocol,
                           "corrected_bits": packet["corrected_bits"]}
            self.expires = found["expires_at"]
            self.end = packet["end"]
            self.above = band if self.method == "hop" else codec.band_after(band)
            if self.expired(self.clock()) or "key" not in found or self.above is None:
                return True
            self.progress("unverified")
        elif self.method == "hop" and packet["start"] >= self.end and text.startswith(card.PREFIX):
            # A second invitation closes the first pair. Never attach a later proof across it.
            return True
        elif band == self.above and packet["start"] >= self.end and card.is_proof(text):
            self.proof = text
            # A foreign proof need not prevent the right one reaching us.
            return card.signature(self.packet["text"], text) == "verified"
        return False

# Aamio Bridge 0.1.0a5

**Alpha pre-release.** Forward sealed Aamio carry frames between two explicitly configured serial modems. The bridge holds no private keys. It sees routing hints, timing, size and direction. A routing hint does not authenticate an endpoint.

```sh
python -m pip install "aamio-bridge[serial]==0.1.0a5"
python -m pip check
aamio-bridge demo
aamio-bridge link limits --help
```

Use Python 3.10 or later in a new virtual environment. The demo uses simulated ports. Two verified endpoint receipts are expected. A modem acknowledgement only records local handoff. Real hardware requires distinct ports, compatible frame limits, matching speeds and firmware that echoes each TXID in TXOKID or TXERRID. Do not substitute an untagged acknowledgement.

The Windows pilot passed 27 tests. They included tagged serial endpoints, expired sends, late acknowledgements, interrupted frames and port reopening. No physical modem pair was tested. Verify driver and firmware behavior, time budgets, short and long disconnects, power loss and signed receipts in both directions before relying on the bridge.

## Norsk bruksveiledning

Forhåndsversjonen bruker to navngitte serieporter og to verifiserte offentlige nøkler. Broen har ingen private nøkler, ingen oppdagelse, ingen disk og ingen videresending etter utløp. Den ser retning, tid, rammestørrelse og fire byte mottakerhint. Kun endepunktene kan kontrollere signaturen. Et hint kan både kollidere og kopieres.

`aamio-bridge demo` kjører en håndtrykkstest med to midlertidige parter, forseglet melding og signert sluttkvittering begge veier. Den tester RX, TXID og TXOKID med simulert klokke og uten fysiske porter.

## Kontroller før du kobler til

```powershell
$until = [DateTimeOffset]::UtcNow.AddMinutes(10).ToUnixTimeSeconds()
aamio-bridge link limits --left-key=$left --right-key=$right --expires $until --left-layout 240,8,1848,1000 --right-layout 128,8,952,500
```

Hver profil angir rammebyte, antall rammer, bufferbyte og nominelle rammebyte per sekund. Standard i eksempelet er 240,8,1848,1000 på venstre side. Uten eksplisitte valg brukes denne profilen begge veier. Kontroller mot faktiske egenskaper på begge sider. Eksempelruten har plass til min(1848,952) = 952 konvoluttbyte, eller 805 innholdsbyte før egne metadata. Den svakeste siden begrenser begge retninger. Kjerne og endepunkter får ingen automatisk beskjed om disse grensene.

`layout_envelope_bytes` viser hva rammer og buffer rommer. `envelope_bytes` og `content_bytes` tar også med køplass, ventetid, rammehoder og ti sekunders sendebudsjett. Tallene forutsetter tom kø, fullt budsjett og tilstrekkelig gjenværende rutetid. Ved null konvoluttbyte kan ruten ikke bære en forseglet melding. Enhetenes egne grenser, radiotid, seriell koding og forsinkede svar kan redusere kapasiteten ytterligere.

Bare for avtalt prøve på to ulike lokale porter med `pyserial>=3.5` installert gjennom pakken med tilvalget `[serial]` og støtte for TXID, TXOKID og TXERRID. Sett variablene for portnavn etter lokal kontroll. Ved bruk av `aamio-serial` på endene krever denne prøven `AAMIO_SERIAL_PROTOCOL=tagged`, riktig rammestørrelse og hastighet samt fastvare med samme protokoll. Standard der er 64 byte og legacy.

```powershell
aamio-bridge link run --monitor --left-key=$left --right-key=$right --expires $until --left-layout 240,8,1848,1000 --right-layout 128,8,952,500 --left-port $portA --right-port $portB
```

- Kun forhåndsvalgt rute, høyst åtte ventende konvolutter, 16 384 rammebyte, 45 sekunders kø og 12 sekunders svarfrist per forsøk i hver retning. Fire byte hint er ingen autentisering. En ugyldig avsender kan bruke opp et budsjett.
- Per retning høyest 256 forsøk og ti sekunder beregnet sendetid per rullerende minutt. Ved knapp plass avvises en hel konvolutt med `budget_exhausted` før første forsøk. Hvert forsøk teller også ved feil. Minste pause mellom rammeforsøk er forrige rammelengde delt på nominell hastighet. Pausen og budsjettet gjelder per prosess. De håndhever ingen fysiske senderegler. Kontroller faktisk kapasitet separat.
- `--monitor` skriver JSON-linjer med `version=1`, `kind=bridge`, `observed_at`, `state=up|stopped`, `queued`, `handed_over` og `tx_unknown`. Tøm stdout løpende. Stopp uten sluttrad må oppdages på alder. Uten flagget vises flere tellere, inkludert budsjettavslag.
- `handed_over` teller et komplett sett av positive, matchende modemsvar. Endepunktets signerte kvittering bekrefter mottaket på det nivået protokollen angir. Varig lagring må bekreftes av mottakerprogrammet. Fra en gammel portøkt eller etter fristen er svaret ubrukelig. Portbrudd stopper broen. Start på nytt etter kontroll. Allerede påbegynte driverkall kan fullføres etter utløp.

Kjør `python -m pytest -q programs/bridge/tests` fra kildekatalogen med installert pakke. Ekstra test på Linux med pseudoterminaler er `python programs/bridge/tests/serial_pty.py -v`. Ingen fysisk utgivelse før reell kapasitets- og avbruddsprøve med begge ender.

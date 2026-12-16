# Aamio Relay 0.1.0a5

**Alpha pre-release.** Store sealed Aamio carry envelopes for a later handoff. Use one local SQLite database per direction. The operator controls when to import or export each binary envelope. The relay holds no partner keys, starts no network listener and cannot confirm end-to-end delivery.

```sh
python -m pip install "aamio-relay==0.1.0a5"
python -m pip check
aamio-relay demo
aamio-relay spool --help
```

Use Python 3.10 or later in an isolated environment. The demo uses two temporary homes and the core's own commands, `aamio carry export` and `aamio carry import`, from aamio 0.7.19. Expect `waiting` before the receipt comes back, `confirmed` only after the sender verifies the receipt, and zero confirmations from the relay. Delayed one-way delivery requires explicitly configured endpoints with reliable clocks. Never synchronize a live database or forward an unfinished file.

The Windows pilot passed 20 tests. Restart, duplicate input, storage limits, a damaged queue, expiration and interrupted export were tested locally. Physical store-and-forward, power loss and atomic export on the target filesystem remain field checks. Verify both directions and the SHA-256 of each transferred envelope before use.

## Norsk bruksveiledning

Bruk én lokal SQLite-kø per retning og Aamio fra 0.7.19 i 0.7-serien, som har `aamio carry export` og `aamio carry import`. Reléet tar imot forseglede AMC1-konvolutter som binærfiler. Det har ingen egne nøkler, kan verken lese eller endre den forseglede meldingen og kan aldri utstede sluttkvittering. Køformatet `aamio-carry-spool/1` er uendret fra 0.1.0a3. Bruk nye databaser til prøvene. Ingen automatisk migrering eller sletting.

`aamio-relay demo` prøver hele reisen lokalt med to midlertidige hjem, separate køer og en ordinær forseglet kvittering. Avsenderen går fra `waiting` til `confirmed` først når kjernen har lest og kontrollert kvitteringen. Demoen bruker kjernens egne kommandoer: `aamio carry allow`, `aamio carry export` og `aamio carry import`. Mottakeren tar en melding bare fra en partner den har gitt tillatelse og navngir med `--from`, og bare når den stoler på klokken sin. Den endrer ingen standardinnstillinger.

## Hele turen med kjernen

Avsenderen A og mottakeren B er partnere i hvert sitt hjem. B gir tillatelse én gang. Hver kommando kontrolleres med avslutningskoden.

```powershell
aamio carry export B "melding" --out ut\m1.amc                      # hos A
aamio-relay spool init to.db --to=$keyB                            # på reléet, én gang
$item = aamio-relay spool put to.db ut\m1.amc --ttl 3600 | ConvertFrom-Json
aamio-relay spool export to.db $item.id inn\m1.amc
aamio carry allow A                                                # hos B, én gang
aamio carry import inn\m1.amc --from A --receipts kvitteringer     # hos B
aamio carry import KVITTERING.amc --from B --receipts ubrukt       # hos A, etter returkøen: confirmed
aamio carry list                                                   # hos A
```

Kvitteringen går tilbake gjennom en egen kø med A sin offentlige nøkkel, `spool init from.db --to=$keyA`.

## Eksplisitt filflyt

Fra en ny privat arbeidsmappe. Angi mottakerens kontrollerte offentlige nøkkel i `$key` og en eksisterende, fullstendig binær konvolutt i `$inputFile`. Unngå synkronisering av aktiv SQLite-fil. Kjør bare med egne lokale filer under operatørens kontroll.

```powershell
aamio-relay spool init to.db --to=$key
$item = aamio-relay spool put to.db $inputFile --ttl 300 | ConvertFrom-Json
aamio-relay spool list to.db
aamio-relay spool stats to.db
aamio-relay spool checkpoint to.db
aamio-relay spool export to.db $item.id copy.amc
```

Kontroller avslutningskoden etter hver kommando. Stopp ved feil. Eksport skriver først en privat `.part`-fil i målmappen, kjører `fsync`, kontrollerer kø og frist på nytt og gjør den ferdige filen synlig uten å erstatte eksisterende mål. Windows bruker navnebytte. Andre plattformer krever lokale harde lenker. Et brått prosessavbrudd kan etterlate en `.part`-fil. Send aldri slike filer videre. Kontroller SHA-256 mot `$item.id` før overføring og på nytt hos mottakeren. Ved usikkert utfall, sjekk målet før nytt forsøk. Feil etter at filen ble synlig eller strømbrudd gir ingen garanti om lagring.

Identiske innsendelser forlenger ingen frist. For kvitteringen opprettes en egen returfil og kø med den opprinnelige avsenderens offentlige nøkkel. Operatøren må selv flytte filene. Ingen automatisk ruting, nettverkslytter, endepunktadapter eller automatisk retur i denne versjonen.

Kommandoen `aamio-relay spool drop to.db $item.id` fjerner den angitte lokale raden permanent og returnerer `discarded_unknown`. Bruk den kun etter uttrykkelig valg. Eksport, utløp, en framtidig klokke eller en statusavlesning sletter aldri data. Ingen garanti for fysisk sikker sletting. 

## Lagre tidspunkt ved kontroll

`spool stats` og `spool list` er øyeblikksbilder uten skriving. Om en rad går ut ved sekund 60, kan `stats` vise 0 ved 60 og deretter 1 ved 59 etter tilbakesetting. Bruk `spool checkpoint` når en beslutning skal bygge på varig registrert tid, også etter omstart. Kontroller klokken **før** kommandoen og bruk resultatet fra den. Et senere kontrollpunkt kan ikke bevise hva en tidligere avlesning viste.

Kontrollpunktet validerer alle rader og lagrer gjeldende tidsgrense `floor` i én transaksjon. Resultatet inneholder `state=checkpointed`, `floor`, `queued` og antallet `expired_unknown`. Ved en kontroll på sekund 60 avvises ny bruk ved sekund 59 med `clock_behind`. Ved 60 er den utløpte raden fortsatt lagret og kan ikke eksporteres. Gjør kontrollen separat for hver retning. Monitor skal bare bruke `stats`.

## Grenser og tillit

- Lokal eksportfrist `--ttl` er 1–604 800 sekunder. Signert frist ligger inne i konvolutten og kan være kortere. Kjernen vurderer denne selv, med sin egen klokketoleranse. En feil klokke hos mottakeren påvirker utfallet. Etter en skrivende operasjon eller eksport med for rask klokke kan køen avvise videre arbeid med `clock_behind` til tiden har tatt igjen lagret terskel. Statistikk flytter ingen terskel.
- Maks 32 rader og 256 KiB konvoluttdata per kø, også etter utløp. SQLite og indekser kommer i tillegg. Fire byte hint styrer kun valg av kø. Filens digest oppdager forandring ved en feil. Bare kjernen kan verifisere opphav og endelig levering. Avsender, mottaker og mellomledd trenger vern av sine lokale filer.
- `spool stats` gir ett objekt med `version=1`, `kind=relay`, `observed_at`, `state=sampled`, `queued` (fortsatt eksporterbare rader) og `confirmed=0` (reléet har aldri bevis). Tom aktiv kø kan også bety at fristen har løpt ut. Se `spool list` for ID-er og utløp. Status er en lokal avlesning. Avslutningskode 2 betyr feil. En manglende avlesning må behandles som ukjent.

Kjør `python -m pytest -q programs/relay/tests` med installert pakke. Import og eksport ved endepunktene er `aamio carry export` og `aamio carry import` fra aamio 0.7.19. Før generell bruk trengs fortsatt uavhengig gjennomgang, driftsprøve med avbrudd og eierbeslutning om hvem som får slette.

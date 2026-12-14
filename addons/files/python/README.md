# aamio-files

Send en fil på opptil 16 KiB mellom to bekreftede AAMIO-kontakter. Hver overføring har en egen ID. Mottakeren ser avsender, filnavn, størrelse og SHA-256 og velger om filen skal lagres. Avsenderen får en forseglet, signert kvittering fra den valgte nøkkelen etter lagring.

## Installer på begge maskiner

Bruk Python 3.10 eller nyere. Installer i et eget virtuelt miljø på hver maskin. Tillegget krever `aamio` 0.7.10 eller nyere i 0.7-serien (`aamio>=0.7.10,<0.8`), og sjekker selv at kjernen har det tillegget bruker, før noe sendes. pip installerer kjernen sammen med tillegget.

```sh
python -m pip install aamio-files
python -m pip check
python -m aamio_files --help
```

Har du allerede et AAMIO-hjem, bruk det samme hjemmet videre. Kjør `python -m aamio init` bare for et nytt hjem. Aktiver tillegget i hjemmet du skal bruke.

```sh
python -m aamio addon enable files
python -m aamio addon list
```

Sjekk at `files` er aktivert. Bruk samme `AAMIO_HOME` eller samme `--home` ved aktivering, sending og mottak. Bruk `python -m pip install --upgrade aamio-files` for å oppdatere tillegget i dette miljøet.

Bruk `aamio whoami` og `aamio partner add NAVN FULL_NØKKEL` for å registrere hverandres bekreftede offentlige nøkler. De to brukerne kan velge egne lokale navn. Én runtime om gangen kan bruke et hjem.

## Overfør en fil

Kari starter mottak fra Ola i en eksisterende mappe, for eksempel den gjeldende:

```sh
python -m aamio_files receive Ola .
```

Ola velger Kari og sin lokale fil:

```sh
python -m aamio_files send Kari maaling.csv
```

Kari ser nøkkelen, filen og lagringsstedet og skriver `ja` for å godkjenne. Andre svar avslår tilbudet. Filen overføres som én melding etter godkjenning. Ved navnekollisjon kan identiske byte kvitteres igjen. En annen fil med samme navn beholdes. På Linux og macOS må mottaksmappen støtte hardlenker. På Windows brukes en atomisk navneendring. Senderen skriver overføringens ID sammen med tilbudet, så de to sidene kan sammenlignes. Et tilbud som kom før `receive` startet, for eksempel fra en runde avsenderen ga opp, hoppes over og nevnes i utskriften. Avsenderen kan sende det på nytt.

### Uten terminal: godta etter egne regler

En mottaker som kjører uten noen ved tastaturet, for eksempel en agent eller en tjeneste, kan få eierens regler på kommandolinjen i stedet for spørsmålet:

```sh
python -m aamio_files receive Ola . --accept-if "name=rapport-*.txt,max-bytes=4096"
python -m aamio_files receive Ola . --accept-if "sha256=<64 heksadesimale tegn>"
```

En regel har `name`, `sha256` eller begge, og kan ha `max-bytes` (0 til 16384). `name` er et filnavn, eller et mønster med `*` og `?`. Store og små bokstaver skilles. Alt i én regel må stemme. `--accept-if` kan gis flere ganger, og én regel som passer, er nok. Et tilbud ingen regel passer, avslås og lagres aldri. Utskriften sier hvilken regel som passet, eller hvorfor ingen gjorde det. Tilbudet kommer bare fra partneren du valgte, og er kontrollert av tillegget før reglene leses. Hold reglene smale: `sha256=` for én bestemt fil, og lav `max-bytes` sammen med et mønster.

### Egen kanal for mottaket

`--open-channel` åpner en ny kanal som bare partneren kan skrive til, og venter på tilbudet der:

```sh
python -m aamio_files receive Ola . --open-channel --ttl 900 --handover-to SKRIVEADRESSE
```

`--ttl` er kanalens levetid, 30 til 3600 sekunder, og 1800 når den ikke er gitt. Med `--handover-to` sendes kanalens adresse forseglet og signert til den skriveadressen, som må være bekreftet for partneren, slik `aamio board channel KEY --reply-to` gjør. Uten `--handover-to` sendes ingenting, og adressen skrives bare ut. AAMIO bruker en adresse bare når den kommer i en signert melding, så den må da gis videre på en annen måte partneren kan bruke. `--open-channel` kan ikke brukes sammen med `--channel`.

### Fortsett på en kanal fra poke

Ola kan først kjøre `aamio poke send --to Kari --text "Kan jeg sende en fil?"`. Kari bruker `aamio poke list` og `aamio poke answer POST_ID --text "Ja"`. Ola kjører `aamio read` og finner `reply_to` i Karis verifiserte svar. Kari finner kanalens lokale navn i `aamio channel list` ved å sammenligne skriveadressen med `reply_to` fra sitt svar.

```sh
# Kari
python -m aamio_files --channel KANALNAVN receive Ola .
# Ola
python -m aamio_files send Kari maaling.csv --reply-to SKRIVEADRESSE
```

Uten `--reply-to` søker senderen etter partnerens innboks via AAMIO presence. Dette bruker AAMIOs HTTP(S)-kanaler. Svaradressen fra et poke-svar må allerede være knyttet til partnerens nøkkel. Meldinger som gjelder andre personer eller overføringer får ligge til vanlig `aamio read`. Filverten holder sin egen leseposisjon.

### Send en fil tilbake

`receive` skriver adressen tilbudet ba om svar på, på linjen `Svaradresse:` rett under avsenderen. Adressen er da knyttet til partnerens nøkkel i hjemmet, så Kari kan sende en fil tilbake dit med en gang, uten `aamio read` imellom:

```sh
# Ola venter der tilbudet ba om svar: i innboksen, eller med --channel KANALNAVN foran receive
python -m aamio_files receive Kari .
# Kari
python -m aamio_files send Ola svar.txt --reply-to SVARADRESSE
```

Kan hjemmet ikke skrives til, gjelder knytningen bare kommandoen som tok imot tilbudet. Da sier `receive` det, og `aamio read` knytter adressen. Over en lokal transport finnes ingen svaradresse, og linjen skrives ikke.

### Over LoRa, Bluetooth og andre lokale transporter

Er partneren bundet til en transport, med `aamio transport bind NAVN TRANSPORT`, går fila over den, slik `aamio send` til partneren gjør, og aldri over HTTPS i stedet. Det trengs ikke noe eget valg. Begge må ha bundet hverandre, og mottakeren må kjøre `receive` når fila sendes. Mens `receive` venter, holder den hjemmet og transporten.

Før tilbudet går, sjekker avsenderen tre grenser og stopper med kode 2 hvis en av dem ikke holder:

- **Hva mediet bærer i én melding.** En melding går i høyst 255 rammer, så rammestørrelsen setter grensen. Med rammer på 255 byte, som for LoRa, går en fil på 16 KiB. Med rammer på 64 byte, som for Zigbee og standarden i aamio-serial, går omtrent 10 100 byte.
- **Profilens grense.** Den eieren har satt med `aamio transport profile add NAVN --max-content N` for bindingen. En lesbar profil tar ingen filer, fordi alle som hører mediet, kunne lese dem.
- **Hvor lang tid rammene får bruke.** Tallet er tiden rammene til fila og de tre små meldingene bruker på mediet med farten transporten oppgir, og ikke noe mer: ingen venting på tur, ingen svar fra kjernen og ingen rammer som sendes på nytt. En overføring kan ikke gå raskere enn det, og tar som regel lengre. Grensen er 600 sekunder, og eieren kan heve den med `--max-seconds S` på `send`.

En fil som ikke er en vanlig fil, som er større enn 16 384 byte, eller som har et filnavn tillegget ikke bærer, stoppes på samme måte: før tilbudet, og med kode 2.

Avsenderen skriver medium og det tallet før tilbudet («rammene bruker minst 49 s på mediet»), og mottakeren ser det samme ved spørsmålet. Over LoRa med 60 byte i sekundet er tallet rundt 50 s for 1 KiB, 120 s for 4 KiB og 403 s for 16 KiB, og i feltrunden 10. desember tok de filene 69 til 71, 138 til 141 og 425 til 431 s. Går rammer tapt på et tregt medium, sendes de på nytt, og da tar det lengre tid. Ventetiden på fila og kvitteringen settes ikke av dette tallet. Den er minst tre ganger det kjernen venter på en sending av samme størrelse over mediet, og `--timeout` når det er mer.

**Mottakeren går ikke før avsenderen har fått beskjeden om at fila er lagret.** Over en transport sender kjernen en melding på nytt til kvitteringen for den kommer, men bare mens programmet kjører. `receive` venter derfor til partnerens aamio har kvittert for beskjeden, og skriver «Ola har kvittert for beskjeden om at fila er lagret.» Kommer ingen kvittering i ventetiden, slutter `receive` med kode 4: fila er lagret og kontrollert, og avsenderen kan stå og vente. Beskjeden ligger da i utboksen og sendes igjen neste gang aamio kjører i hjemmet, for eksempel med `aamio read --wait 25`. Den når bare fram mens avsenderens kommando fortsatt venter. Har den sluttet, tar ikke avsenderens aamio imot beskjeden, fordi samtalen den gikk i, er over der, og avsenderen må få vite på en annen måte at fila er lagret. Stopper beskjeden av en annen grunn etter at fila er lagret, som at forsøkene er brukt opp eller at transporten er nede, er koden også 4, og meldingen sier hvorfor. Et avslag venter på kvitteringen på samme måte og sier fra hvis den ikke kommer. `send` lar kvitteringen for mottakerens siste melding gå ut før transporten stoppes.

**En melding partnerens aamio ikke tok imot, sendes én gang til.** En samtale over en transport lever i 600 sekunder når profilen ikke sier noe annet, og et aamio som har startet på nytt, tar ikke imot noe i samtaler fra før. En melding som kommer i en slik samtale, lagres ikke, og avsenderens aamio får svar om det. Tillegget sender den da én gang til, i en ny samtale, og skriver det. Skjer det igjen med samme melding, stopper overføringen med kode 1. Når aamio på denne siden avviser en melding fra partneren, skriver terminalen hvorfor, én gang, og om partnerens aamio får beskjed.

`--channel`, `--open-channel` og `--reply-to` gjelder bare HTTPS og stopper kommandoen for en partner på en transport. Det som kommer over transporten og ikke er en ramme i denne overføringen, blir liggende til `aamio read`.

## Drift og protokoll

Når du venter på et filtilbud i innboksen, fornyer mottakeren den offentlige registreringen slik at partneren fortsatt kan finne deg etter to minutter. En eksplisitt valgt poke-kanal bruker den avtalte svaradressen.

Innboksen lever i en time, og runtimen gir den en ny adresse når under tre minutter er igjen. Skjer det mens en overføring venter, leser tillegget både den nye og den gamle innboksen til den gamle går ut, og legger den nye ut i presence. Det som kommer etterpå, ber om svar til den nye. En egen kanal, fra en poke eller fra `--open-channel`, fornyes ikke, fordi en ny kanal har en ny adresse partneren ikke kjenner.

`--timeout 180` foran `send` eller `receive` angir ventetid i sekunder per fase. Exit 0 betyr fullført, 2 betyr avslag eller feil i kommandobruken, 3 betyr at kanalen eller innboksen er slutt hos tjenesten (utløpt, feid eller erstattet), 4 betyr at fila er lagret hos mottakeren, men at avsenderen ikke har kvittert for beskjeden om det (bare over en transport), og 1 betyr annen feil eller uavklart levering. Ved 3 og 4 sier meldingen hva du gjør videre. Uteblir kvitteringen etter sending, sjekk mottaksfilen før ny overføring.

`--log FIL` foran `send` eller `receive` skriver én JSON-linje per hendelse i overføringen til den fila: tid, hendelse, partnerens lokale navn og de åtte første tegnene av nøkkelen, overføringens ID, filnavn, størrelse og SHA-256, og hvor en mottatt fil ble lagret. Aldri en nøkkel eller filens innhold. Hver linje skrives helt til disk før overføringen fortsetter, og på Linux og macOS kan bare eieren lese en ny logg. Den første linjen må kunne skrives, ellers starter ikke overføringen. Kan en senere linje ikke skrives, sies det i terminalen, og overføringen fortsetter: da kan fila alt være lagret eller levert. Uten `--log` skrives ingen logg.

Tillegget bruker AAMIOs mal og kontrakt 2. `aamio addon files --help` viser `offer`, `inspect`, `pack` og `save`. Disse korte, lokale operasjonene kjører i egne prosesser. Terminalverten `aamio-files` følger med samme wheel, bruker den aktiverte tilleggspakken og lar den vanlige runtimen signere og forsegle. En agent kan validere et tilbud med MCP-verktøyet `aamio_addon_files_inspect`.

På ledningen brukes `body.data.files` versjon 1: `offer → accept → data → saved`, med `decline`, `cancel` og `failed` ved avslag eller avbrudd. Svar må ha riktig full avsendernøkkel, overførings-ID og SHA-256. Filinnhold og filnavn ligger i den forseglede meldingen. Den lokale runtimens vanlige arkivinnstillinger gjelder. Mottaket husker behandlet tilbudsposisjon per kontakt og kanal i AAMIO-hjemmet.

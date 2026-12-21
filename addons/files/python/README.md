# aamio-files 0.5.0

Send a file to one verified aamio partner, and get a signed word back once it is saved and checked at the other end. Files up to 16 KiB go directly, sealed in a message. Larger files, up to 16 MiB, go through encrypted storage that both partners approve. The editions for Python, Node and PHP send each other both. This Python edition can also resume an interrupted transfer of up to 1 MiB over a sealed local transport, when both ends choose `--v2`.

**Files over 16 KiB.** A file of up to 16 MiB can go to an inbox partner through encrypted storage. Both partners must approve before upload. The default is [AiSense Storage](https://aisense.no/free-public-api-storage-api-endpoint). Choose `--big-files-storage custom|webdav|folder|off` to change it or turn it off. The partner needs 0.5.0a5 or later in Python or PHP, or 0.5.0-alpha.5 or later in Node. A partner with 0.4.x takes files up to 16 KiB.

```sh
python -m pip install aamio-files
aamio addon enable files
# Kari takes one file from Ola, and allows storage for this command. Start this one first.
aamio-files receive Ola . --allow-storage --accept-if "name=report.pdf,max-bytes=2097152"
# Ola sends to Kari
aamio-files send Kari report.pdf --allow-storage
```

Both partners register each other's confirmed public key with `aamio partner add NAME FULL_KEY` first. The next section has the settings and limits in Norwegian. [The Node edition's README](https://github.com/aisenseapi/aamio-js/tree/main/addons/files#larger-files-and-consent) has the same ones in English.

## Store filer

Begge ender trenger 0.5.0a5 eller nyere i Python og PHP, eller 0.5.0-alpha.5 eller nyere i Node. En partner med 0.4.x svarer ikke på et slikt tilbud, og avsenderen får vite det når ventetiden er ute. Vanlige filer på opptil 16 KiB går fortsatt direkte. En partner på lokal transport bruker aldri ekstern lagring. Med `--v2` kan Python fortsatt gjenoppta en overføring på opptil 1 MiB over en forseglet lokal transport.

For filer fra 16 385 byte til og med 16 MiB via innboksen foreslår klienten kryptert lagring. Begge parter må ha valgt samme leverandør og kunne nå samme lager. Kontroller partner, vert og fil på terminalen. Lagringstjenesten kan se IP-adresser, størrelse og tidspunkt. Filen lastes først opp etter at mottakeren har godtatt.

| `--big-files-storage` | Lokalt oppsett |
| --- | --- |
| `aisense` | Standard. [AiSense Storage](https://aisense.no/free-public-api-storage-api-endpoint) har kvoter og et utløp på 24 timer. Klienten ber om høyst tre nedlastinger. |
| `custom` | Sett `AAMIO_STORAGE_URL` til HTTPS-basen for et AiSense-kompatibelt API. Klienten bruker `POST /max_downloads/3` med ett `multipart/form-data`-felt kalt `file` med filnavn `blob.bin`, og `GET /{uuid}/sha256/{hash}`. |
| `webdav` | Sett `AAMIO_STORAGE_URL` til en eksisterende HTTPS-mappe som støtter betinget PUT og GET. |
| `folder` | Sett `AAMIO_STORAGE_DIR` til lokal absolutt sti til samme delte mappe på begge maskiner. Dropbox eller Google Drive kan stå for synkroniseringen. Mottakeren venter på at objektet blir helt, så lenge som én nedlasting kan ta. |
| `off` | Slå av ekstern lagring. En for stor fil blir avvist. |

Velg med `AAMIO_BIG_FILES_STORAGE` eller overstyr for én kommando med `--big-files-storage`. For `webdav` og `custom` kan du oppgi verdien til Authorization-feltet lokalt i `AAMIO_STORAGE_AUTHORIZATION`. Hold den hemmelig. Bruk en fast adresse uten påloggingsdata, spørring eller fragment. Klienten følger ingen omdirigeringer eller adresser fra partneren. HTTP er bare tillatt på 127.0.0.1 for testing.

Én opplasting eller nedlasting kan ta fem seksdeler av `--timeout`, og høyst 150 sekunder: 150 med standardverdien på 180. En fil på 16 MiB trenger da en linje på rundt 1 Mbit/s. Bruk samme `--timeout` i begge ender.

Ubetjent bruk krever tillatelse for den valgte partneren. `--allow-storage` gjelder én kommando. Mottakeren trenger i tillegg en passende `--accept-if`-regel. Start mottakeren først.

```sh
# Kari mottar fra Ola
aamio-files receive Ola . --allow-storage --accept-if "name=rapport.pdf,max-bytes=2097152"
# Ola sender til Kari
aamio-files send Kari rapport.pdf --allow-storage
```

Du kan sette `AAMIO_STORAGE_PARTNER_KEY` til én partners bekreftede, fulle offentlige nøkkel for å forhåndsgodkjenne den konfigurerte leverandøren. Fjern variabelen for å trekke tilbake samtykket før neste kommando og før du bytter vert eller leverandør. Et bytte på kommandolinjen krever ny godkjenning. Et tidligere opplastet objekt blir liggende.

Bare krypterte byte med tilfeldig engangsnøkkel legges i lageret. Referanse og nøkkel går i en signert, forseglet melding. Beskytt AAMIO-hjemmet. Vanlig lesing av innboksen kan arkivere dekrypterte meldinger lokalt. Bruk en egen privat mottaksmappe utenfor synkronisering. Rydd selv opp i WebDAV og delt mappe etter bruk.

Kun `saved` fra partneren bekrefter at filen ble lagret og kontrollert. Ved tidsavbrudd er utfallet ukjent. Kjør da de samme to kommandoene en gang til. Ligger filen hos mottakeren fra før, med samme navn, størrelse og SHA-256, svarer den `saved` med en gang, og ingenting lastes opp. Ellers sendes filen på nytt fra begynnelsen.

## Resume a transfer: format 2, Python only

Use Python 3.10 or later in a new virtual environment. This release requires aamio 0.7.16 or later in the 0.7 series. The example uses the LAN transport.

```sh
python -m pip install aamio-files "aamio-lan==0.2.0"
python -m pip check
python -m aamio_files --help
```

Choose a separate home on each side. Verify both public keys, add the other party under a name and bind a single sealed route. Use dedicated test directories. A receiver's allow rule grants permission to store matching files. Choose a narrow rule and maximum size. Start one receiver per network operation.

```sh
# On Bob's machine, with Alice saved as alice
aamio-files receive alice incoming --v2 --allow report.txt --max-bytes 1048576
# On Alice's machine, with Bob saved as bob
aamio-files send bob report.txt --v2 --single-attempt
aamio-files list bob
```

After an interruption, use `aamio-files status bob ID` with the original transfer ID. An unknown outcome can mean the file was already stored. If the journal shows missing blocks, use `aamio-files resume bob report.txt ID --single-attempt` with the unchanged source. Only `saved` confirms a matching file at the time of the check. A transport receipt confirms less. Single attempt limits each outgoing message locally and cannot retract frames already handed off.

## Evidence and field limits

Before 0.5.0 the three editions were sent to each other in every direction, locally and over the internet with aamio.at and AiSense Storage: with a lost receipt, a download cut off or slowed down, the time limit, a name in use and partners with older releases. Two physical machines, a Windows PC and a Surface on ARM64, passed seven steps between them, two of them through a synced Dropbox folder. The format 2 pilot passed 126 tests in 0.5.0a3 over loopback LAN and a simulated radio, with process termination, a missing final acknowledgement and recovery with the same ID. Physical power loss, a full disk on target hardware and interrupted transfers over real BLE or acoustic links are not tested. Keep backups of both endpoints.

## Norsk bruksveiledning

Eksemplet bruker LAN. Bruk en ny mappe og samme hjem i hver kommando på én maskin. Installasjon fra et lokalt lager med verifiserte hjul kan gjøres med `--no-index --find-links ./bundle` i tillegg til versjonsvalgene over.

Bruk separate testhjem. Velg et nytt, privat `AAMIO_HOME` før oppstart og bruk det konsekvent. På frakoblet prøve settes `AAMIO_HOST` og `AAMIO_BOARD` til `http://127.0.0.1:9` og LAN begrenses til loopback. Prøvene i `tests/test_v2_live.py` oppretter og fjerner alt dette automatisk. Ved manuell bruk velger du den kontrollerte offentlige nøkkelen til motparten og konfigurerer transporten for ditt oppsett.

```sh
python -m aamio whoami
python -m aamio partner add PARTNER FULL_NØKKEL
python -m aamio addon enable files
python -m aamio addon enable lan
python -m aamio transport bind PARTNER lan
python -m aamio addon list
```

Bruk bare én prosess per hjem om gangen. Bruk aamio 0.7.16 eller nyere for `local_send_until`.

## Overfør en liten fil direkte (format 1)

Kari starter mottak fra Ola i en eksisterende mappe, for eksempel den gjeldende:

```sh
python -m aamio_files receive Ola .
```

Ola velger Kari og sin lokale fil:

```sh
python -m aamio_files send Kari maaling.csv
```

Kari ser nøkkelen, filen og lagringsstedet og skriver `ja` for å godkjenne. Andre svar avslår tilbudet. Filen overføres som én melding etter godkjenning. Ligger samme fil der fra før, kvitteres den igjen. Har en annen fil navnet, avslås tilbudet før noe sendes, og fila som ligger der, blir aldri overskrevet. På Linux og macOS må mottaksmappen støtte hardlenker. På Windows brukes en atomisk navneendring. Senderen skriver overføringens ID sammen med tilbudet, så de to sidene kan sammenlignes. Et tilbud som kom før `receive` startet, for eksempel fra en runde avsenderen ga opp, hoppes over og nevnes i utskriften. Avsenderen kan sende det på nytt.

### Uten terminal: godta etter egne regler

En mottaker som kjører uten noen ved tastaturet, for eksempel en agent eller en tjeneste, kan få eierens regler på kommandolinjen i stedet for spørsmålet:

```sh
python -m aamio_files receive Ola . --accept-if "name=rapport-*.txt,max-bytes=4096"
python -m aamio_files receive Ola . --accept-if "sha256=<64 heksadesimale tegn>"
```

En regel har `name`, `sha256` eller begge, og kan ha `max-bytes` (0 til 16 384 for direkte overføring eller opptil 16 777 216 med godkjent ekstern lagring). `name` er et filnavn, eller et mønster med `*` og `?`. Store og små bokstaver skilles. Alt i én regel må stemme. `--accept-if` kan gis flere ganger, og én regel som passer, er nok. Et tilbud ingen regel passer, avslås og lagres aldri. Utskriften sier hvilken regel som passet, eller hvorfor ingen gjorde det. Tilbudet kommer bare fra partneren du valgte, og er kontrollert av tillegget før reglene leses. Hold reglene smale: `sha256=` for én bestemt fil, og lav `max-bytes` sammen med et mønster.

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

## Filformat 2, bare i Python

Velg en eksisterende privat mottaksmappe utenfor hjemmet. `--allow` er forhåndssamtykke til å lagre filer med navnet eller mønsteret du velger. Bruk en konkret regel, gjerne også `--max-bytes`. Start en ny mottaker for hver nettverkskommando. Etter en pause med `--pause-after`, og etter `status` for en overføring som kan gå videre, venter mottakeren i stedet på `status` og `resume` til sin egen `--timeout` er ute, slik den gjør når avsenderen stopper uten å si fra. Begge skal ha valgt hverandres nøkkel og samme transport.

```text
aamio-files receive anna mottatt --v2 --allow "rapport.txt" --max-bytes 1048576
aamio-files send bjorn rapport.txt --v2 --single-attempt
aamio-files list bjorn
aamio-files status bjorn ID
aamio-files resume bjorn rapport.txt ID --single-attempt
aamio-files sync bjorn kilde --select "rapport.txt" --dry-run
aamio-files sync bjorn kilde --select "rapport.txt" --apply --plan-sha256 HASH --single-attempt
```

- `aamio --home DIR files` kan erstatte `aamio-files`. Overføringen gjelder én avtale med 24 timers frist, høyst 1 MiB og 256 deler på 512–8192 byte hver, med mulig kortere siste del. Standard er 8192. Bruk minst 4096 for 1 MiB. Mediets egne grenser gjelder fortsatt.
- `--timeout` angis før underkommandoen, i sekunder per ventefase. Standard er 180. Bruk minst 65 for store filer for å gi rom for lokal hastighetsregulering. Dette setter ingen samlet sluttid. `--max-seconds` gjelder beregnet sendetid per fil.
- Standard kan la kjernen sende utestående meldinger senere når andre kommandoer bruker samme hjem. `--single-attempt` på `send --v2`, `resume` og `sync` begrenser hver ny utgående melding til ett lokalt forsøk. En del som er kommet til motparten kan fortsatt lagres. Valget trekker ingen melding tilbake og gjelder ikke tidligere overføringer.
- `list` viser lokal historikk. `status` spør mottakeren uten å opprette sluttfilen. Et uavklart resultat (kode 4 i format 2) kan bety at fila er lagret. Kontroller status med opprinnelig ID før nytt forsøk. Bruk `resume` med samme ID og uendret fil når journalen viser uferdige deler. Ved `quota` kan fire åpne overføringer eller 2 MiB reservert for samme partner være årsaken. Fullfør eksisterende overføringer først. Ingen automatisk sletting av mål.
- `saved` betyr at filen stemte ved kontrollen. En senere status sjekker filen på nytt. Avtalte men uferdige data og lokale metadata ligger i private journaler. Kvitteringer hos mottaker beholdes normalt i opptil sju døgn.
- `sync` deler navn, størrelser og SHA-256 allerede ved forhåndsvisning. Bare nye filer kopieres etter kontroll av planens hash, partner og utvalg. Ingen undermapper, sletting, overskriving eller automatisk retur til innboksen. Kontroller hver fil etter et avbrudd.

# aamio-files

Send en fil på opptil 16 KiB mellom to bekreftede AAMIO-kontakter. Hver overføring har en egen ID. Mottakeren ser avsender, filnavn, størrelse og SHA-256 og velger om filen skal lagres. Avsenderen får en forseglet, signert kvittering fra den valgte nøkkelen etter lagring.

## Installer på begge maskiner

Bruk Python-miljøet der du kjører AAMIO. Versjon 0.2.1 bruker Python-runtimen aamio 0.7.9. Installer wheel-filen lokalt og aktiver tillegget i ditt vanlige AAMIO-hjem.

```sh
python -m pip install ./aamio_files-0.2.1-py3-none-any.whl
python -m aamio addon enable files
```

For nye hjem, kjør `aamio init` først. Bruk `aamio whoami` og `aamio partner add NAVN FULL_NØKKEL` for å registrere hverandres bekreftede offentlige nøkler. De to brukerne kan velge egne lokale navn. `--home` og `AAMIO_HOME` fungerer som i AAMIO. Én runtime om gangen kan bruke et hjem.

## Overfør en fil

Kari starter mottak fra Tom i en eksisterende mappe, for eksempel den gjeldende:

```sh
python -m aamio_files receive Tom .
```

Tom velger Kari og sin lokale fil:

```sh
python -m aamio_files send Kari maaling.csv
```

Kari ser nøkkelen, filen og lagringsstedet og skriver `ja` for å godkjenne. Andre svar avslår tilbudet. Filen overføres som én melding etter godkjenning. Ved navnekollisjon kan identiske byte kvitteres igjen. En annen fil med samme navn beholdes. På Linux og macOS må mottaksmappen støtte hardlenker. På Windows brukes en atomisk navneendring.

### Fortsett på en kanal fra poke

Tom kan først kjøre `aamio poke send --to Kari --text "Kan jeg sende en fil?"`. Kari bruker `aamio poke list` og `aamio poke answer POST_ID --text "Ja"`. Tom kjører `aamio read` og finner `reply_to` i Karis verifiserte svar. Kari finner kanalens lokale navn i `aamio channel list` ved å sammenligne skriveadressen med `reply_to` fra sitt svar.

```sh
# Kari
python -m aamio_files --channel KANALNAVN receive Tom .
# Tom
python -m aamio_files send Kari maaling.csv --reply-to SKRIVEADRESSE
```

Uten `--reply-to` søker senderen etter partnerens innboks via AAMIO presence. Dette bruker AAMIOs HTTP(S)-kanaler. Svaradressen fra et poke-svar må allerede være knyttet til partnerens nøkkel. Meldinger som gjelder andre personer eller overføringer får ligge til vanlig `aamio read`. Filverten holder sin egen leseposisjon.

## Drift og protokoll

Når du venter på et filtilbud i innboksen, fornyer mottakeren den offentlige registreringen slik at partneren fortsatt kan finne deg etter to minutter. En eksplisitt valgt poke-kanal bruker den avtalte svaradressen.

`--timeout 180` foran `send` eller `receive` angir ventetid i sekunder per fase. Exit 0 betyr fullført, 2 betyr avslag eller feil i kommandobruken, og 1 betyr feil eller uavklart levering. Uteblir kvitteringen etter sending, sjekk mottaksfilen før ny overføring.

Tillegget bruker AAMIOs mal og kontrakt 2. `aamio addon files --help` viser `offer`, `inspect`, `pack` og `save`. Disse korte, lokale operasjonene kjører i egne prosesser. Terminalverten `aamio-files` følger med samme wheel, bruker den aktiverte tilleggspakken og lar den vanlige runtimen signere og forsegle. En agent kan validere et tilbud med MCP-verktøyet `aamio_addon_files_inspect`.

På ledningen brukes `body.data.files` versjon 1: `offer → accept → data → saved`, med `decline`, `cancel` og `failed` ved avslag eller avbrudd. Svar må ha riktig full avsendernøkkel, overførings-ID og SHA-256. Filinnhold og filnavn ligger i den forseglede meldingen. Den lokale runtimens vanlige arkivinnstillinger gjelder. Mottaket husker behandlet tilbudsposisjon per kontakt og kanal i AAMIO-hjemmet.

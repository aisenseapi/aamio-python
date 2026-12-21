# aamio-files 0.5.0

Send a file to one verified aamio partner, and get a signed word back once it is saved and checked at the other end. Files up to 16 KiB go directly, sealed in a message. Larger files, up to 16 MiB, go through encrypted storage that both partners approve. The editions for Python, Node and PHP send each other both. This Python edition can also resume an interrupted transfer of up to 1 MiB over a sealed local transport, when both ends choose `--v2`.

**Files over 16 KiB.** A file of up to 16 MiB can go to an inbox partner through encrypted storage. Both partners must approve before upload. The default is AiSense. Choose `--big-files-storage custom|webdav|folder|off` to change it or turn it off. The partner needs 0.5.0a5 or later in Python or PHP, or 0.5.0-alpha.5 or later in Node. A partner with 0.4.x takes files up to 16 KiB. [Setup, permissions and limits](python/README.md#store-filer).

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

A pause with `--pause-after`, and a status that says the transfer can go on, leave the receiver waiting for `status` and `resume` until its own `--timeout`, as a sender that stops without a word does. After an interruption, use `aamio-files status bob ID` with the original transfer ID. An unknown outcome can mean the file was already stored. If the journal shows missing blocks, use `aamio-files resume bob report.txt ID --single-attempt` with the unchanged source. Only `saved` confirms a matching file at the time of the check. A transport receipt confirms less. Single attempt limits each outgoing message locally and cannot retract frames already handed off.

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

[Detaljer om format 1 og 2](python/README.md) · [Endringer](CHANGELOG.md)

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

## Uavhengige lokale tester

Installer pakken og testavhengigheter i eget miljø først. Kjør fra denne mappen. Pek `AAMIO_JS_CHECKOUT` på en lokal kopi av aamio-js med Node-avhengigheter for å få med de to HTTP-prøvene mot en lokal testtjener. Kontroller eventuelle hopp, særlig LAN og simulert radio.

```sh
python -B check.py
python -B -m unittest discover -s tests -v
```

Valgfri test av eldre klienter krever originalpakken fra feltrunden og kjernen 0.7.15 med Files 0.4.4. Kjør i samme virtuelle miljø. Skriptet kontrollerer to faste SHA-256 før det leser de eldre modulene fra hjulene. Ingen nedlasting eller endring av den installerte pakken.

```sh
python -B tests/check_compat.py BUNDLE_DIRECTORY AAMIO_PYTHON_0.7.15_CHECKOUT
```


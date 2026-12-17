# aamio-files

Et selvstendig Python-tillegg for å sende en valgt fil til en bekreftet AAMIO-kontakt. [Installasjon, sending og mottak](python/README.md).

## Installer med pip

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

## Bygg og kontroller

Fra denne mappen kan du bygge en wheel med `python -m pip wheel --no-deps ./python -w dist`. Installer wheel-filen i et testmiljø. Kjør deretter:

```sh
python check.py
python -m unittest discover -s tests -v
```

Sett `AAMIO_JS_CHECKOUT` til en lokal kopi av aamio-js med Node-avhengighetene installert for å ta med integrasjonsprøven. `AAMIO_FILES_PEER_PYTHON` kan peke på Python i et annet miljø med samme wheel installert. Prøven bruker midlertidige hjem og en HTTP-tjeneste på loopback. Tavlens watch-kall bruker testtjenestens find for hvert sted. Klientene utfører vanlig signering, forsegling og filkontroll.

Integrasjonsprøven går gjennom poke og svar, avslag, mottak av 16 KiB, mottak etter eierens regel uten spørsmål, signert lagringskvittering og direkte overføring via presence. En tredje kontakt sender vanlige meldinger og svar med samme fil-ID mens mottakeren vurderer tilbudet.

Rundturen over radio sender en fil på 16 KiB mellom to hjem som er bundet til hverandre over den simulerte radioen fra aamio-sim-radio, uten noen tjeneste. Den viser at en vanlig melding fra samme partner blir liggende til `aamio read`, at en fil som ikke får plass med rammer på 64 byte, stoppes før tilbudet, og at et tregt medium stoppes av `--max-seconds`. Den kjøres når `aamio_sim_radio` kan importeres og er navngitt i `AAMIO_ADDONS`.

Hovedsuiten i aamio-python kjører kontrollen og prøvene herfra mot kjernen i treet, i `tests/test_addon_files.py`. Integrasjonsprøven er med når aamio-js ligger ved siden av repoet med Node-avhengighetene installert, eller når `AAMIO_JS_CHECKOUT` peker på en slik kopi. Rundturen over radio er alltid med.

## Avgrensning

Versjon 0.4.6 støtter aamio fra 0.7.10 i 0.7-serien og bruker samme meldingsformat som 0.2.0 til 0.4.5. Formatet står som prøvevektorer i [vectors/format1.json](vectors/format1.json), som denne utgaven skriver og har med i pakken som `aamio_files/format1.json`, og som Node- og PHP-utgaven og nettleserdelen `aamio-files/core` på npm prøves mot. Standardmottakeren fornyer presence mens den venter på et filtilbud i innboksen, og følger innboksen når runtimen gir den ny adresse. En partner som er bundet til en lokal transport, får fila over den, innenfor grensene for mediet.

I feltprøven fant PC-en mottakeren etter 133,8 sekunder. På CardputerZero kom Groks tilbud etter 207,56 sekunder. Begge avsendere fikk signert lagringskvittering. Hva som er endret fra versjon til versjon, står i [CHANGELOG.md](CHANGELOG.md).

Med 0.2.0 ble filer sendt begge veier mellom PC og CardputerZero over USB og mellom Grok og CardputerZero over offentlige AAMIO. I den siste prøven brukte kortet PC-ens internettforbindelse. Filgrensen er 16 KiB per overføring.

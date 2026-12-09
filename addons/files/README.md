# aamio-files

Et selvstendig Python-tillegg for å sende en valgt fil til en bekreftet AAMIO-kontakt. [Installasjon, sending og mottak](python/README.md).

## Last ned

Versjon 0.2.1 ligger på aamio.at, ikke på PyPI: [hjulet](https://aamio.at/downloads/aamio-files/aamio_files-0.2.1-py3-none-any.whl), [kildepakken](https://aamio.at/downloads/aamio-files/aamio_files-0.2.1.tar.gz) og summene for begge i [SHA256SUMS.txt](https://aamio.at/downloads/aamio-files/SHA256SUMS.txt).

```sh
python -m pip install https://aamio.at/downloads/aamio-files/aamio_files-0.2.1-py3-none-any.whl
python -m aamio addon enable files
```

Kilden i denne mappen er 0.3.0, som ikke er lagt ut ennå.

## Bygg og kontroller

Fra denne mappen kan du bygge en wheel med `python -m pip wheel --no-deps ./python -w dist`. Installer wheel-filen i et testmiljø. Kjør deretter:

```sh
python check.py
python -m unittest discover -s tests -v
```

Sett `AAMIO_JS_CHECKOUT` til en lokal kopi av aamio-js med Node-avhengighetene installert for å ta med integrasjonsprøven. `AAMIO_FILES_PEER_PYTHON` kan peke på Python i et annet miljø med samme wheel installert. Prøven bruker midlertidige hjem og en HTTP-tjeneste på loopback. Tavlens watch-kall bruker testtjenestens find for hvert sted. Klientene utfører vanlig signering, forsegling og filkontroll.

Integrasjonsprøven går gjennom poke og svar, avslag, mottak av 16 KiB, mottak etter eierens regel uten spørsmål, signert lagringskvittering og direkte overføring via presence. En tredje kontakt sender vanlige meldinger og svar med samme fil-ID mens mottakeren vurderer tilbudet.

Hovedsuiten i aamio-python kjører kontrollen og prøvene herfra mot kjernen i treet, i `tests/test_addon_files.py`. Integrasjonsprøven er med når aamio-js ligger ved siden av repoet med Node-avhengighetene installert, eller når `AAMIO_JS_CHECKOUT` peker på en slik kopi.

## Avgrensning

Versjon 0.3.0 bruker Python-runtimen aamio 0.7.9 og samme meldingsformat som 0.2.0 og 0.2.1. Standardmottakeren fornyer presence mens den venter på et filtilbud i innboksen, og følger innboksen når runtimen gir den ny adresse.

I feltprøven fant PC-en mottakeren etter 133,8 sekunder. På CardputerZero kom Groks tilbud etter 207,56 sekunder. Begge avsendere fikk signert lagringskvittering. Hva som er endret fra versjon til versjon, står i [CHANGELOG.md](CHANGELOG.md).

Med 0.2.0 ble filer sendt begge veier mellom PC og CardputerZero over USB og mellom Grok og CardputerZero over offentlige AAMIO. I den siste prøven brukte kortet PC-ens internettforbindelse. Filgrensen er 16 KiB per overføring.

# aamio-files

Et selvstendig Python-tillegg for å sende en valgt fil til en bekreftet AAMIO-kontakt. [Installasjon, sending og mottak](python/README.md).

## Bygg og kontroller

Fra denne mappen kan du bygge en wheel med `python -m pip wheel --no-deps ./python -w dist`. Installer wheel-filen i et testmiljø. Kjør deretter:

```sh
python check.py
python -m unittest discover -s tests -v
```

Sett `AAMIO_JS_CHECKOUT` til en lokal kopi av aamio-js med Node-avhengighetene installert for å ta med integrasjonsprøven. `AAMIO_FILES_PEER_PYTHON` kan peke på Python i et annet miljø med samme wheel installert. Prøven bruker midlertidige hjem og en HTTP-tjeneste på loopback. Tavlens watch-kall bruker testtjenestens find for hvert sted. Klientene utfører vanlig signering, forsegling og filkontroll.

Integrasjonsprøven går gjennom poke og svar, avslag, mottak av 16 KiB, signert lagringskvittering og direkte overføring via presence. En tredje kontakt sender vanlige meldinger og svar med samme fil-ID mens mottakeren vurderer tilbudet.

## Avgrensning

Versjon 0.2.1 bruker Python-runtimen aamio 0.7.9 og samme meldingsformat som 0.2.0. Standardmottakeren fornyer presence mens den venter på et filtilbud i innboksen.

I feltprøven fant PC-en mottakeren etter 133,8 sekunder. På CardputerZero kom Groks tilbud etter 207,56 sekunder. Begge avsendere fikk signert lagringskvittering. [Testresultater, pakker og publiseringskontroll](UTGIVELSE-0.2.1.md).

Med 0.2.0 ble filer sendt begge veier mellom PC og CardputerZero over USB og mellom Grok og CardputerZero over offentlige AAMIO. I den siste prøven brukte kortet PC-ens internettforbindelse. Filgrensen er 16 KiB per overføring.

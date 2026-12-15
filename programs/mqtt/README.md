# Aamio MQTT 0.1.0a4 · en måleserie til én partner

**Forhåndsversjon for avgrensede feltprøver.** Pakken krever Python 3.10 eller nyere, `aamio>=0.7.16`, `aamio-lan==0.2.0` og `paho-mqtt>=2.1,<3`. Kjerneversjon 0.7.16 tilfører sendefristen `local_send_until`.

Oppgaven er å oversette én enkelt prosentmåling om gangen. Les ett emne på en betrodd megler på 127.0.0.1, gi én fersk prosentverdi til en navngitt Aamio-partner og avslutt. Den rapporterte identiteten tilhører oversetteren. En sensor behøver ingen Aamio-nøkkel. Megleren og dens lokale publisister må allerede være betrodd for denne målingen.

## Prøv i et eget testmiljø

Etter publisering kan du installere med `python -m pip install aamio-mqtt==0.1.0a4` i et separat virtuelt miljø. Før publisering bruker du kontrollert hjul med samme kjernekrav. Kjør `python -m pip check`. Lag to egne testhjem. Slå på lan og legg inn den andre partens kontrollerte offentlige nøkkel og forseglet LAN-binding i hvert hjem, som beskrevet i `addons/lan/README.md`. Bruk kun dette paret i disse hjemmene. Ingen annen prosess skal eie avsenderens hjem. Mottakeren må lytte på sin LAN-transport. Bytt om portene hos mottaker.

```powershell
$env:AAMIO_LAN_BIND = '127.0.0.1'
$env:AAMIO_LAN_PORT = '39351'
$env:AAMIO_LAN_PEERS = '127.0.0.1:39352'
$env:AAMIO_LAN_BROADCAST = 'none'
aamio-mqtt --home $testHome --to kjeller "--expect-key=$publicKey" --sensor tank1 --port 1883 --seconds 30
```

Når `listening` vises, publiser fra en annen terminal på samme maskin med samme Python-miljø og en eksisterende lokal testmegler. Øk `seq` ved hver ny måling. Eksempelet publiserer bare i den lokale MQTT-testen.

```python
import json, time
from paho.mqtt.publish import single
sample = {"seq": 1, "measured_at": int(time.time()), "level_pct": 42}
single("aamio/sensors/tank1/level", json.dumps(sample), hostname="127.0.0.1", port=1883,
       qos=1, retain=False)
```

Les lokal status uten å åpne radio, megler eller identitet.

```powershell
aamio-mqtt --home $testHome "--expect-key=$publicKey" --sensor tank1 --status
```

## Fra LAN til andre medier

Velg én forseglet binding med `--via`. Utgangspunktet er `lan`. Installer og aktiver mediet i begge testhjem. Kontroller navn, nøkkel, profil og rute på begge sider. Sett LAN-variablene bare ved LAN. Aamio eier overføringen, og megleren er alltid på samme maskin som programmet. En Bluetooth-gateway kan bruke seriell transport. BLE krever egen kompatibel periferienhet.

- `--count 1..100` gir en avgrenset serie med ny abonnementsbekreftelse per verdi. Standard er 1. Hver måling får eget `--seconds`-budsjett hos megleren. Stopp ved første resultat uten bekreftelse. Samme Runtime og økt kan brukes om igjen. Ingen kø for målinger som ble publisert mens lytteren var borte.
- `--valid-for 1..3600` regnes fra måletidspunktet, standard 300. `--min-interval 0..3600` er avstanden mellom måletidspunkter. For korte intervaller gir `rate_limited`. Velg samme gyldighet hos mottaker, se `examples/receive_level.py` i kildearkivet.
- På andre medier enn LAN kontrolleres annonsert minimumstid og kapasitet for en liten måling før abonnement. `validity_shorter_than_transmission` betyr at selv denne målingen trenger mer tid. Det faktiske tidsbehovet inkluderer også åpning av økt, svar og eventuell venting på mediet. Utløp stopper nye lokale rammer. Allerede sendte rammer og kvitteringer kan komme senere.
- På lyd kreves minst 300 s for både intervall, gyldighet og profilens åpningstid. Prøv 600 s i et isolert par. Hop bruker hørbar lyd. Velg samme metode på begge sider. Start med lavt volum ved en fysisk prøve. Visning avventer fersk, verifisert og forseglet melding. Ikke spill lyd i en automatisert PC-test.

```powershell
# Kun når to testhjem er satt opp med earshot-link og hver sin simulerte luftport
$env:AAMIO_EARSHOT_METHOD = 'hop'
$env:AAMIO_EARSHOT_MODE = 'audible'
$env:AAMIO_EARSHOT_AIR = '39361'
$env:AAMIO_EARSHOT_AIR_PEERS = '39361,39362'
aamio-mqtt --home $testHome --to kjeller "--expect-key=$publicKey" --sensor tank1 --via earshot-link --valid-for 600 --min-interval 300 --seconds 60
```

## Hvis megleren stopper

`--seconds` gir én samlet ventetid for å finne megleren, abonnere og motta første gyldige måling. Tiden for sending og kvittering kommer etter dette. Hvis megleren starter sent eller forbindelsen forsvinner, viser programmet `reconnecting` på standard feilstrøm. Det venter først 0,25 sekunder, deretter 0,5, 1 og maksimalt 2 sekunder. Hvert forsøk bruker en ny forbindelse til samme lokale port og et nytt abonnement på samme emne. Først etter at megleren har bekreftet abonnementet, vises `listening` igjen. Et uttrykkelig avslag på tilkobling eller abonnement stopper forsøket.

Prøv i et isolert testmiljø med en periodisk nivåmåler.

1. Send måling 8 og kontroller utfallet lokalt. Start lytteren igjen med `--seconds 60`.
2. Stopp den lokale testmegleren etter `listening`. La lytteren fortsette. Start testmegleren på samme port og vent på ny `listening`.
3. Send en kopi av 8, så en måling med høyere nummer, men eldre måletid enn 8. Begge skal ignoreres. Send så en fersk måling 9 med samme eller nyere måletid enn 8. Bare denne skal videresendes.
4. Kontroller at mottakeren har én ny bekreftet melding med nummer 9. Kontroller også `--status` i avsenderhjemmet. Ved ukjent resultat skal du undersøke mottak og utboks før du trekker en konklusjon.

En måling som kun ble sendt mens lytteren var frakoblet, kan gå tapt. Sensoren må fortsette å publisere ferske målinger. Klienten venter på én måling om gangen. Den kobler fra mens Aamio sender. Andre målinger i dette tidsrommet kan gå tapt.

## Hva utfallet betyr

- `confirmed` krever bekreftet resultat på den valgte ruten fra kjernen. Det sier ingenting om en videre fysisk handling. `no_fresh_sample` betyr at ingen godkjent ny verdi kom innen ventetiden. `stopped` betyr at oppsett, lagring eller forbindelsen feilet. Bruk status før du vurderer ny måling.
- `unknown` betyr at det ikke foreligger noen sikker kvittering. Ikke start en ny sending av samme nummer. Sjekk mottakerens logg.
- `not_sent` gjenoppretter forrige sekvens og tid. Publiser samme verdi igjen bare mens den er fersk.
- `--status --history` viser siste 20 lokale forsøk. Databasen beholder eldre rader.
- Denne forhåndsversjonen bruker `local_send_until` og maksimalt ett lokalt forsøk per melding. Ved omstart kan en fersk måling gå tapt. Allerede overleverte rammer kan komme sent frem.
- MQTT 3.1.1 og QoS 1 ved abonnement. Maks 256 byte ASCII, nøyaktig tre heltallsfelt, måletidspunkt i UTC-sekunder, alder 0–300 s som standard, 0–100 prosent, positivt stigende sekvensnummer. Beholdte meldinger merket ved levering avvises. En megler kan fjerne retain-flagget ved direktedistribusjon. Mottakeren må også sjekke `valid_until` før verdien brukes. Videresendingen setter `type=mqtt.level.v1`, `source=local-broker`, `sensor` og `unit=%`. Ingen kommandofelt, egendefinert tekst eller eksterne megleradresser.
- Velg én eksplisitt lokal IPv4-adresse for LAN, uten broadcast. Programmet avviser avvikende kjente adressehint ved start og før sending. LAN-kjernen kan lære adresser underveis. Bruk loopback eller et avgrenset testnett. Adresselisten er ingen nettverksbrannmur. Ingen TLS eller autentisering mot lokal testmegler. En lokal prosess med skriverett på emnet kan forfalske verdier eller sende et høyt sekvensnummer. Unngå flerbrukerverten uten tilgangskontroll i megleren. Ikke koble denne prøven til styring.

## Testgrunnlag og grenser i felt

I forkant av forhåndsversjonen besto 55 prøver på Windows med kjerne 0.7.16rc1 og en lokal amqtt-megler. LAN på loopback og simulert radio mottok to målinger hver i én økt. Simulert hørbar tonehopping gjennom Earshot-link mottok én. Hele prøven med lyd, inkludert oppstart og rydding, tok 49,062 s ved femdobbel simuleringshastighet. Signatur, forsegling, riktig kanal, riktig partner, sekvens, gyldighet og kvittering ble kontrollert. Sensoren var syntetisk og ga 42 %. Reell batterimåling på CardputerZero med denne versjonen, fysisk lyd, BLE, TCP og serieport gjennom megleren samt langtidsdrift med brudd gjenstår. De foregående interne byggene med samme versjonsnummer krevde en privat kjerne. Bruk et rent miljø og kontroller hjulfingeravtrykket mot utgivelsen.

### Planlegg antall målinger

Kjernen bruker inntil 10 000 poster per partner og 100 000 per hjem. Hver måling bruker én post på hver side. Hver ny forseglet økt med utfordring krever ytterligere én hos avsender og to hos mottaker. Mottatt kvittering frigjør ikke automatisk alle disse postene. Ved ny økt hver gang fylte en prøve i minnet mottakeren ved måling 3 334 med 30 s intervall. Bare gjenbruk av økten løser heller ikke 20 160 målinger per uke.

Eksempelet i kildearkivet gir et overslag ut fra brukte poster per partner og totalt i hvert hjem. Oppgi null bare for tomme testhjem. Her er 100 verdier per prosess en plan for flere serier. Eksempelet gjør ingen tilkobling og leser ingen brukerdata.

```powershell
python -I -B examples/budget.py --sender 0 0 --receiver 0 0 --seconds 604800 --interval 300 --batch 100 --lifetime 3600 --window 600 --reserve 500
```

Det gir 2 016 målinger, 202 økter og 2 218 / 2 420 nye poster ved jevn takt, uten tap eller opprydding. Én ny økt per måling bruker 4 032 / 6 048. Tallene gjelder postgrenser. De beskriver ikke ledig disk, når neste oppstart lykkes, eller varig kapasitet. Programmet anslår hele perioden uten å regne inn fremtidig sletting. Kode 0 betyr innenfor begge overslag, 3 krever gjenbruk og 4 går over planlagt budsjett. Kode 2 betyr ugyldige argumenter. Ikke slett historikk for å omgå grenser. Stopp ved ukjent resultat eller full lagring og kontroller begge ender.

## Gjenta kontrollene

Sett `AA_TEST_BROKER_PY` til en egen Python 3.10 med `amqtt==0.11.4`. Kjør `python -m pytest -q tests` fra `programs/mqtt` med installert hjul og `pytest`, LAN 0.2.0, sim-radio 0.1.0 og Earshot med hop (0.9.0). Ved prøving av kildetreet i `aamio-python`, sett `AA_MQTT_TREE=1` slik at pytest og underprosessene bruker den lokale kjernen og tilleggene. La den stå usatt ved hjulprøven. Integrasjonsprøven starter selv megler på en ledig port på 127.0.0.1 og begge Aamio-endepunktene med midlertidige nøkler. Uten variabelen blir meglerprøven hoppet over. Se [Paho-klienten](https://eclipse.dev/paho/files/paho.mqtt.python/html/client.html) og [beholdte meldinger](https://www.home-assistant.io/integrations/mqtt/#using-retained-state-messages).

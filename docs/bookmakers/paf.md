# PAF Espanya (`paf`)

- **Implementació:** `scrapers/paf.py` (`PafScraper`, v1.0, endpoints funcionals Kambi `pafes` + infraestructura i contracte injectable de `SurebetMonitor-PAF`).
- **Transport:** `httpx` sobre API Kambi `eu1.offering-api.kambi.com/offering/v2018/pafes`: `/group.json`, `/listView/{sport}/all/all/all/matches.json`, `/event/live/open.json` i opcionalment `/betoffer/event/{id}.json`.
- **Cobertura verificada en directe (2026-11-28):** `5.394` quotes en `1.116` esdeveniments i `25` esports (`4.435` prematch, `959` directe), `2,80 MB` en `2,74 s` (mode ràpid sense detalls per partit).
- **Mercats:** `1X2`, `MONEYLINE`, `OVER_UNDER`, `HANDICAP`, `BTTS` i `MARKET_OTHER` (`1.058` registres conservats lossless).
- **Regles especials i limitacions:**
  - Emet `sport="football"` al registre Kambi (el motor `engine/matcher.py` normalitza `football` <-> `soccer` automàticament).
  - Quotes i línies escalades per `1000` (Kambi).

## Actualització 2026-11-29

La verificació individual utilitza el detall de l'esdeveniment amb client temporal. Un 404/410 confirma absència i un error de xarxa o parseig deixa la candidata pendent. Els totals i BTTS distingeixen partit, meitats i sets. Les ofertes combinades i les finestres curtes es mantenen com a `MARKET_OTHER`.

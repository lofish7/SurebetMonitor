# Betfair Sportsbook Espanya (`betfair_sportsbook`)

- **Implementació:** `scrapers/betfair_sportsbook.py` (`BetfairSportsbookScraper`, v1.0, adaptat de `lofish7/surebets` sobre `httpx`).
- **Transport:** `POST` JSON només lectura a `scan-inbf.betfair.es/.../facet/v1/search` (descoberta dinàmica `EVENT_TYPE` + `COMPETITION`/`EVENT`/`MARKET`) i `smp.betfair.es/.../getMarketPrices` en lots de `75` mercats.
- **Cobertura verificada en directe (2026-11-28):** `57.694` quotes en `682` esdeveniments i `13` esports (`54.955` prematch, `2.739` directe), `12,38 MB` en `16,97 s`.
- **Mercats:** `OVER_UNDER` (`4.896`), `1X2` (`1.407`), `BTTS` (`858`), `MONEYLINE` (`298`), `HANDICAP` (`148`) i `MARKET_OTHER` (`50.087` mercats addicionals conservats lossless).
- **Regles especials i limitacions:**
  - Fixed Odds (0% comissió, a diferència de Betfair Exchange).
  - Exclou curses de cavalls/galgos (`eventTypeIds` 7 i 4339).
  - Respecta `max_events_per_sport: 250` i `max_markets_per_event: 20` per controlar el nombre de lots `getMarketPrices`.

## Actualització 2026-11-29

El sondeig desa les metadades per mercat en memòria. La verificació recupera un mercat concret o fins a 20 de l'esdeveniment amb `getMarketPrices`, enllaçant la selecció pel seu ID. `skip_other` permet ometre mercats desconeguts. Les regles de retirada del guanyador del partit i dels sets són diferents. [Regles de Betfair Sportsbook](https://www.betfair.es/aboutUs/Sportsbook.Rules.And.Regulations/)

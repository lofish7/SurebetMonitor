# Betway Espanya (`betway`)

- **Implementació:** `scrapers/betway.py` (`BetwayScraper`, v3.0, híbrid `SurebetMonitor` + `lofish7/surebets`).
- **Transport:** `curl_cffi` (`fetch_text_curl`) sobre pàgines RSC de `https://betway.es/es/es/sports/cat/{cat}`, `/calendar`, `/grp/...` i `/boosts` (`Super Cuotas`), amb descoberta dinàmica d'esports i deduplicació per `(event_id, market_id, selection_id)`.
- **Cobertura verificada en directe (2026-11-28):** `3.807` quotes úniques en `1.177` esdeveniments i `18` esports (`3.450` prematch, `357` directe), `94,03 MB` en `46,5 s` (incloent alguns reintents temporals per `http_error` en grups concrets).
- **Mercats:** `1X2`, `MONEYLINE`, `OVER_UNDER`, `HANDICAP`, `BTTS` i conservació de mercats desconeguts a `MARKET_OTHER`.
- **Regles especials i limitacions:**
  - **Pagament anticipat incompatible:** Betway separa explícitament `win-draw-win` (estàndard) de `win-draw-win-1up`, `win-draw-win-2up` i `two-goals-ahead` (`settlement_rule="betway_<marketCName>"`). Per defecte (`include_promo_variants=false`) no els barreja al `1X2` estàndard i el motor impedeix creuar-los com a surebet falsa.
  - Volum alt per pàgina HTML RSC (`~94 MB` en descoberta completa multi-categoria).

## Actualització 2026-11-29

Els calendaris de futbol, bàsquet i tennis tenen prioritat abans que els grups. El mercat de guanyador de bàsquet amb pròrroga identificada té la variant `incl_ot`. La comprovació per calendari té memòria cau de 15 s per esport i conserva el timestamp de la resposta compartida.

# Jokerbet Espanya (`jokerbet`)

- **Implementació:** `scrapers/jokerbet.py` (`JokerbetScraper`, v1.0, base de 16+ esports de `SurebetMonitor-Jokerbet` + millores de `lofish7/surebets`).
- **Transport:** `curl_cffi` sobre API Altenar `sb2frontend-altenar2.biahosted.com` (`GetSports`, `GetCategories`, `GetUpcoming`, `GetLive` i opcionalment `GetEventDetails`).
- **Cobertura verificada en directe (2026-11-28):** `7.721` quotes en `1.311` esdeveniments i `15` esports (`7.353` prematch, `368` directe, `12` quotes promocionals `is_boosted=True`), `2,31 MB` en `24,18 s`.
- **Mercats:** `1X2` (`2.054`), `OVER_UNDER` (`1.996`), `BTTS` (`1.084`), `MONEYLINE` (`1.230`), `HANDICAP` (`736`), `OTHER` (`621`).
- **Regles especials i limitacions:**
  - Detecta mercats promocionals de marge `0%` (`is_boosted=True`, `settlement_rule="jokerbet_boost"`).
  - `fetch_event_details` es manté desactivat per defecte (`false`) per evitar >800 peticions seqüencials per cicle; activar-lo amb `max_event_details` acotat permet obtenir mercats secundaris i `PLAYER_PROP`.

## Actualització 2026-11-29

El cicle combina el llistat amb fins a 80 detalls. El tipus 219 de bàsquet inclou pròrroga. Els tipus 203 i 204 requereixen una etiqueta que identifiqui el segon o tercer set, respectivament. La verificació individual reutilitza `GetEventDetails` i la seva fase. [Reglament de Jokerbet](https://www.jokerbet.es/img/logos/pdf/VERAMATIC%20-%20Reglas%20de%20las%20apuestas%20v3.6%20-%202026-03-23.pdf)

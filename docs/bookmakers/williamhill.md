# William Hill Espanya (`williamhill`)

- **Implementació:** `scrapers/williamhill.py` (`WilliamHillScraper`, v1.0, adaptat de `lofish7/surebets` amb agrupació de peticions i circuit breaker persistent).
- **Transport:** `curl_cffi` sobre API NGS (`sports.williamhill.es/data/ngs/matches-competitions/matches/es-es/{sport_id}`).
- **Millores aplicades:**
  - Agrupa múltiples `competitions` en lots separats per coma (`competition_batch_size: 10`) i afegeix pausa (`request_delay_seconds: 0.4`) per evitar ràfegues.
  - `PersistentCooldownStore` (`data/breaker_state.json`): qualsevol HTTP `401/403/405/451` (WAF/CloudFront) aixeca `BlockedError` immediatament, atura tots els esports i persisteix el refredament entre reinicis.
- **Estat de validació:**
  - Verificat offline amb `tests/test_consolidated_scrapers_and_engine.py` (conversió fraccionària -> decimal, `MARKET_OTHER`, estats `SUSPENDED`/`REMOVED` i persistència de cooldown 403).
  - En auditoria real prèvia, peticions sense `competitions` o en ràfega van rebre `HTTP 403` de CloudFront (`17.570` bytes); no s'ha tornat a consultar en directe per respectar la política anti-bloqueig.

## Actualització 2026-11-29

El perfil actual és prematch, amb futbol, bàsquet i tennis configurables i `max_pages: 5`. Es consulten els mercats «Hándicap» i «Total de puntos» de bàsquet. Les respostes 429 activen el refredament persistent amb el valor de `Retry-After` sempre que hi sigui. La consulta global per esport sense filtre de competicions segueix fora de la configuració arran del 403 observat.

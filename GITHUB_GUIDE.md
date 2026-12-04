# Guia per consultar SurebetMonitor a GitHub

El codi del monitor és a `SurebetMonitor/` dins del repositori Prediccions:

`https://github.com/fortiaarumi/Prediccions/tree/main/SurebetMonitor`

## Fitxers principals

- `scrapers/`: els set scrapers (`bet365.py`, `betfair_sportsbook.py`, `betway.py`, `jokerbet.py`, `paf.py`, `williamhill.py`, `winamax.py`).
- `main.py`: cicle, motor d'oportunitats, verificació i publicació.
- `engine/matcher.py` i `engine/calculator.py`: matching i càlcul.
- `core/normalizer.py` i `core/supercuota_parser.py`: normalització i promocions.
- `storage/supabase_publisher.py`: contracte de publicació.
- `tests/`: regressions i proves offline amb fixtures.
- `docs/bookmakers/`: notes per casa.
- `docs/LOFISH_1726923_VERIFICATION_PATCH.md`: causa de positives invisibles a la versió de Lofish i correcció recomanada.

La còpia correspon a `main` local al commit `38774e0`, inclosa la integració `5f79345`. S'han omès configuracions privades, `.env`, dades, SQLite, logs, captures locals i context personal. La plantilla `.env.example` no conté claus.

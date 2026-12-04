# Winamax Espanya (`winamax`)

- **Implementació:** `scrapers/winamax.py` (`WinamaxScraper`, versió 2.1; descoberta de llistats i pàgines individuals amb `PRELOADED_STATE`).
- **Transport:** `curl` del sistema via `fetch_text_curl`, amb codis HTTP, `Retry-After`, límit de quatre consultes detallades simultànies i aturada segura després d'una denegació explícita.
- **Cobertura directa verificada (2026-11-28):** `9.262` quotes en `2.524` esdeveniments i `37` esports (`8.566` prematch, `696` live), `8` supercuotes; `22,65 MB` i `14,09 s`. Aquesta prova tenia `fetch_event_details=false`; no acredita els mercats de la captura 283 del desembre.

## Com funciona la recuperació

- El descobriment consulta la portada i les pàgines d'esport. `parse_tournament(..., include_all_loaded_bets=True)` examina les apostes que ja venen dins de cada `PRELOADED_STATE`; no descarrega automàticament la resta de mercats del partit.
- Amb `fetch_event_details=false` no es consulta cap pàgina `/match/{id}`. Per tant, les apostes que no apareixen al llistat no arriben al parser.
- Amb `fetch_event_details=true`, el scraper consulta una pàgina de detall per cada esdeveniment seleccionat i parseja tots els IDs de `match.bets`. `max_event_details` és un màxim dur de 40 per cicle; `0` desactiva aquests detalls. Els candidats es reparteixen entre esports i el cursor següent es desa a `data/tmp/winamax_detail_queue.json`, de manera que els mateixos primers 40 no es repeteixen cicle rere cicle.
- Les crides s'envien en lots de fins a quatre. Una resposta 429 atura els lots següents i aplica `Retry-After` abans de tornar a consultar Winamax. Un 403/405 eleva `BlockedError` i atura el scraper; només pot acabar el petit lot ja en curs.
- El log `Winamax coverage` exposa cada cicle: esdeveniments, mercats, formes, variants, seleccions, recompte per tipus, detalls demanats/reeixits i durada, bytes del llistat/detall i bytes de payloads en memòria. El resum comú afegeix bytes totals i durada del scraper.
- **La configuració per defecte conserva `fetch_event_details=false`.** La captura 283 no és disponible al repositori i no s'ha fet cap consulta live en aquesta auditoria. El detall augmenta cobertura, però el cost real per cicle no s'ha mesurat; activar-lo sense aquesta dada no permetria afirmar que el monitor conserva la frescor i el rendiment actuals.

## Classificació i preservació

- La taula local cobreix 1X2, doble oportunitat, totals, BTTS, handicap, moneyline, par/impar i props NBA. Els IDs coneguts de totals inclouen gols (`18`), córners (`166`, `177`) i targetes (`139`, `152`); el BTTS principal és `29`. Les etiquetes i el nombre de seleccions es contrasten per als IDs no acreditats per captures.
- No hi ha cap classificació literal `UNSUPPORTED` en aquest repositori. IDs sense regla explícita passen pel classificador d'etiquetes de `core.normalizer`; si no es poden reconèixer queden com `OTHER` (`MARKET_OTHER`). No s'ometen només perquè siguin desconeguts.
- `market_id` conserva el `betId` natiu de la instància del mercat (inclou la línia concreta); `selection_id` conserva l'`outcomeId`. El `marketId` numèric és el tipus de mercat de Winamax que alimenta la classificació. No se substitueix `market_id` pel codi de tipus perquè això podria ajuntar línies diferents. Els `OTHER` afegeixen el codi i l'etiqueta nativa a `market_variant`, i mantenen l'etiqueta nativa de selecció. Quan es desa el payload segur, `raw_ref` permet reproduir els dos IDs i les dades originals.
- La projecció emmagatzema només camps de partit, aposta, selecció, quota i competició necessaris per reproduir la normalització. Exclou camps opacs i alienes als mercats (p. ex. sessió, compte, cookies o credencials). El hash `raw_ref` és el de la projecció segura, no el de l'HTML rebut.

## Persistència de payloads

- `--save` desa snapshots i `scraper_runs`; també desa payloads si `keep_raw_payloads=true` a la configuració. `--save-raw-payloads` desa explícitament només payloads i no snapshots ni `scraper_runs`. Sense cap d'aquestes opcions no s'obre SQLite i no es projecten ni persisteixen payloads, encara que la configuració tingui `keep_raw_payloads=true`. `scripts/run_scraper.py` segueix la mateixa semàntica. Si un payload no es desa, es neteja `raw_ref` dels registres.
- Límits per defecte: `2 MiB` de text UTF-8 per payload, `8 MiB` de projeccions preparades per cicle, `25 MiB` d'emmagatzematge comprimit amb metadades i `256` files, amb retenció de `7` dies i expulsió FIFO quan s'arriba al topall. L'espai lògic de `raw_payloads` queda acotat; SQLite pot conservar pàgines lliures reutilitzables dins del fitxer de base de dades.
- `keep_raw_payloads=false`, una antiguitat fora de retenció o un payload superior al límit impedeixen la persistència sota `--save`. `--save-raw-payloads` és opt-in explícit que l'habilita només per a aquella execució. Supabase no rep payloads. No s'ha canviat l'esquema de `events`, `odds_snapshots` ni `scraper_runs`; `raw_payloads` conté la projecció segura comprimida, no l'HTML original.

## Replay disponible (offline; no és la captura 283)

`tests/fixtures/winamax_match_71945378.json` conté un detall d'un partit i `tests/fixtures/winamax_tournament_32_laliga.json` un llistat congelat. Reproduint el mateix fixture de detall en mode superficial (només `mainBetId`) i en mode detall:

| Mesura del replay d'un esdeveniment | Superficial | Detall complet |
| --- | ---: | ---: |
| Esdeveniments | 1 | 1 |
| Apostes/mercats natius (`betId`) | 1 | 282 |
| Formes normalitzades (tipus, període, línia, variant) | 1 | 277 |
| Variants normalitzades (tipus, període, variant) | 1 | 193 |
| Quotes/seleccions | 3 | 3.576 |
| `MARKET_OTHER` | 0 | 3.363 |
| Mida del fixture de detall al disc | 1.617.893 B | 1.617.893 B |
| Bytes transferits en xarxa | no mesurats | no mesurats |

El detall del fixture conté grups complets de doble oportunitat, over/under de gols 2,5, BTTS, targetes i córners. En aquest partit el parser produeix respectivament `69`, `4`, `4`, `18` i `30` seleccions; també hi ha combinacions incompletes d'alguns mercats de córners. El fixture de llistat separat ocupa `582.336 B` i produeix `55` esdeveniments / `201` registres, però no és una comparació de xarxa abans/després per als mateixos 63 partits.

En cinc replays de parser, la mediana local va ser `4,116 ms` per al llistat (55 esdeveniments) i `158,708 ms` per al detall (1 esdeveniment). La projecció segura del fixture de detall ocupa `505.518 B` sense comprimir i `66.291 B` amb zlib. Aquests valors són de fitxers/replays locals, **no** bytes de xarxa ni durada d'un cicle live.

En set execucions locals, projectar i serialitzar el fixture del llistat (55 esdeveniments) va ocupar `76.406 B` i va trigar `3,283 ms` de mediana. Aquest interval cobreix projecció i serialització, no hash, compressió, SQLite ni el cicle global.

En un benchmark SQLite temporal, projectar, comprimir i desar 16 còpies de detall amb quotes diferents va trigar `410,278 ms`: `8.088.317 B` sense comprimir, `1.060.666 B` en blobs zlib i `1.101.824 B` totals als fitxers SQLite després de tancar. És una prova sintètica local de Windows/Python 3.14; no inclou HTTP ni la resta de scrapers. La suite offline completa passa `233/233` (`8,16 s`); queda l'avís preexistent de dependències `requests`/`urllib3`/`charset_normalizer`.

## Escala i frescor (simulació local, sense HTTP)

La cua s'ha simulat amb un únic esport, pressupost fix de 40 detalls/cicle i interval de configuració de 300 s. La selecció es reparteix pels esports quan n'hi ha més d'un; la durada completa del detall no es coneix.

| Esdeveniments | Cicles per rotació | Mínim a 300 s/cicle | Volum del fixture de detall com a proxy | Projecció segura zlib com a proxy |
| ---: | ---: | ---: | ---: | ---: |
| 63 | 2 | 10 min | 101,9 MB | 4,2 MB |
| 500 | 13 | 65 min | 808,9 MB | 33,1 MB |
| 1.000 | 25 | 125 min | 1,62 GB | 66,3 MB |
| 2.524 | 64 | 320 min | 4,08 GB | 167,3 MB |

El scheduler espera l'interval configurat després que cada cicle acabi. Amb l'última durada superficial observada (`14,09 s` el 28-11) la rotació de 2.524 esdeveniments seria aproximadament `5 h 35 min`; el detall pot allargar-la i no hi ha una mesura live. A `3.576` registres per detall al fixture, `tracemalloc` va observar `3,00 MB` de creixement de parser en un esdeveniment; multiplicar linealment per 40 dona uns `120 MB` addicionals indicatius, no una mesura de pic real del cicle. La simulació de selecció de 2.524 IDs va usar `0,75 MB` de pic i `453 ms` totals pels 64 cicles. Els altres sis scrapers tenen workers independents al pool principal, però la competència de CPU, memòria i xarxa amb quatre detalls concurrents no s'ha mesurat. Per això `fetch_event_details=false` continua sent el valor de producció.

La cua cobreix com a màxim `40 × 12 = 480` detalls per hora teòrica. Amb `2.524` esdeveniments fan falta `64` cicles: `320 min` mínims amb intervals de `300 s`, abans d'afegir la durada del cicle; la frescor màxima real pot ser pitjor per errors i 429. Aquesta rotació supera tant la finestra estricta que aplica SurebetMonitor a quotes utilitzables (prematch: edat/desfasament màxims `480/300 s`; live: `15/8 s`) com la frescor de dues hores indicada per PrediccionsLliga. Per tant, les dades detallades rotatives no es poden considerar actuals per a una surebet només perquè l'adaptador de PrediccionsLliga encara les accepti dins de dues hores.

Conceptualment, més endavant es podria prioritzar una llista configurable de competicions de PrediccionsLliga amb una cua de prioritat ponderada i un pressupost global inalterat de 40. Una quota mínima reservada a la cua general i cursors independents (que no es reiniciïn quan canviï la llista prioritària) evitarien que la resta d'esdeveniments quedés exclosa permanentment. Caldria demostrar-ne l'antiguitat màxima amb fixtures/simulacions i mesurar el rendiment real autoritzat abans de definir pesos o habilitar-la; aquesta priorització no està implementada.

La mida del fixture és un proxy local, no bytes transferits. No s'ha fet cap petició live. Amb els topalls actuals, 40 projeccions de `~505 KB` excedirien el pressupost de `8 MiB` del cicle: només se'n poden retenir unes 16, sense afectar les quotes recuperades. Una simulació SQLite de 2.524 insercions úniques va acabar amb 256 files, `17.008.878 B` lògics de payload i un fitxer principal de `17.108.992 B` (màxim observat igual després de 256, 512, 1.000 i 2.524 insercions); el WAL va estabilitzar-se a `4.202.432 B` abans de tancar. Prova sintètica Windows/Python 3.14, amb una única projecció de fixture repetida amb ID de simulació.

Un bloqueig de fitxer en `data/tmp` serialitza processos del scraper; el cursor es reemplaça atòmicament després de cada lot. Una interrupció abans del checkpoint pot repetir com a màxim el lot en curs (fins a quatre pàgines). En un 429 s'atura després del lot concurrent, es manté el cursor previ i s'aplica `Retry-After`, per reintentar el mateix lot quan es permeti. Errors de xarxa individuals es registren i la rotació continua; aquests esdeveniments es tornen a intentar a la volta següent, de manera que la seva frescor pot superar una rotació nominal.

Els `3.363` `OTHER` del fixture inclouen props de jugador i mercats combinats (per exemple, assistències, golejadors i tipus de targeta); el recompte no implica que 3.363 mercats es poguessin normalitzar com a totals comparables. Al fixture de llistat, les etiquetes observades van ser `Resultado` i `Ganador`; la captura aportada per l'auditoria descriu 63 esdeveniments amb 1X2 complet, però aquesta captura no s'ha pogut reproduir localment.

## Evidència pendent

- La captura 283 de l'1 de desembre no existeix a `data/captures/`; l'únic fitxer d'aquesta carpeta és `moviodds_sample.json`. Per això no es poden comparar per als mateixos 63 partits els bytes reals, el temps del cicle, les variants ni la completesa dels cinc mercats.
- La captura congelada de detall és del 2026-11-28 i verifica que el parser pot llegir aquests mercats quan la font els inclou. No prova que Winamax els oferís a cada esdeveniment ni que el camí de detall fos autoritzat/disponible el dia 1 de desembre.
- En la validació del 2026-12-02 no hi havia una via live autoritzada disponible des de l'entorn (xarxa restringida); no s'ha accedit a Winamax ni a cap monitor actiu. La comparació real de mercats, bytes i durada queda pendent d'una captura facilitada o d'un entorn live autoritzat.
- No s'han fet consultes live, no s'ha consultat MoviOdds, no s'han modificat altres cases, PrediccionsLliga ni taules Supabase.

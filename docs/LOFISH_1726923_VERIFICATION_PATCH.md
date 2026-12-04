# Patch proposat per a `lofish7/SurebetMonitor` (`1726923`)

## Problema reproduït al codi

`_evaluate_and_publish` crida `_verify_candidate_surebets(...)`, però ignora el conjunt/estadístiques de candidates confirmades. Després recalcula les surebets positives a partir de tots els registres i serialitza les potes sense `verification_status="confirmed"`. L'RPC pot acceptar els registres, però el frontend els oculta legítimament. El recompte `upserted: 17` no demostra verificació per pota ni que les positives siguin visibles.

## Canvi mínim

1. Fer que el verificador retorni, a més de les estadístiques existents, els IDs de les oportunitats positives que han passat totes les comprovacions.
2. En construir `p_opportunities`, incloure com a `SUREBET` només les positives amb ID retornat pel verificador.
3. Afegir `verification_status: "confirmed"` a cada pota només per a aquestes positives.
4. Mantenir les candidates pendents/descartades fora del bloc de positives. Conservar les `NEAR_ARB` segons el contracte que ja tinguin.
5. Afegir tests per: dues potes confirmades, una pota pendent, una fallada, dades sense ID i barreja 4 positives + 13 `NEAR_ARB`.

No s'ha modificat ni pujat res a `lofish7/SurebetMonitor`. La recomanació és que Lofish apliqui el patch al seu checkout, executi la seva suite offline i confirmi al payload de cada pota la marca individual abans de publicar.

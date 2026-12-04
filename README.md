# SurebetMonitor

Snapshot del monitor integrat localment a `main` al commit `38774e0` (inclou la integració `5f79345` i la correcció del test aïllat del runner), publicat dins del repositori Prediccions perquè es pugui consultar juntament amb la web.

Inclou els set scrapers, motor, normalització, verificació, publicador Supabase, proves offline i documentació tècnica. No inclou credencials, `.env`, entorn virtual, bases SQLite, `data/`, logs, captures locals ni memòria privada.

## Cases incloses

`scrapers/` conté Bet365, Betfair Sportsbook, Betway, Jokerbet, PAF, William Hill i Winamax. El monitor manté cada scraper aïllat; una casa amb error no atura les altres. Els resultats positius passen per verificació per pota abans de publicar-se.

## Execució local

Requereix Python 3.11+. Instal·la `requirements.txt`, copia `.env.example` a `.env` i omple només les credencials individuals de Supabase que t'hagin assignat. El fitxer `.env` no s'ha de pujar mai a Git.

Per defecte, l'exemple activa les sis cases directes i exclou Bet365, perquè Bet365 depèn de MoviOdds i necessita quota compartida verificada. Per executar un cicle directe:

```powershell
python main.py --once --save --arbs --supabase --bookmakers winamax,betway,paf,jokerbet,betfair_sportsbook,williamhill
```

Per a l'agent remot, executa `iniciar_agent.bat`; l'agent registra el dispositiu i espera una sessió des del web. No executa apostes. Atura'l amb `aturar_agent.bat`.

## Proves offline

```powershell
python -m pytest tests/ -q
```

Consulta [GITHUB_GUIDE.md](GITHUB_GUIDE.md) per localitzar els fitxers i [la proposta de correcció per a Lofish](docs/LOFISH_1726923_VERIFICATION_PATCH.md).

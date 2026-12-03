# Guia ràpida d'instal·lació — PC Lofish (`SurebetMonitor`)

Aquest paquet conté únicament el monitor de quotes i l'agent de control remot, **sense credencials ni claus API**.

## 1. Requisit previ
- Windows 10/11 amb **Python 3.11+** instal·lat (marcant *"Add Python to PATH"* durant la instal·lació).

## 2. Instal·lació en 3 passos
1. **Descomprimeix** `SurebetMonitor-Amic.zip` en una carpeta (per exemple `C:\SurebetMonitor`).
2. Fes doble clic a **`install.bat`**:
   - Crea l'entorn `.venv` i instal·la les dependències.
   - Crea `.env` ja preconfigurat amb `SUREBET_DEVICE_NAME=PC Lofish` i les 5 cases gratuïtes en directe (`SUREBET_BOOKMAKERS`).
   - Obre `.env` al Bloc de Notes perquè enganxis els 4 camps de Supabase que et passarà en Fortià:
     - `SUPABASE_URL`
     - `SUPABASE_PUBLISHABLE_KEY`
     - `SUPABASE_AGENT_EMAIL` (el teu compte d'agent individual)
     - `SUPABASE_AGENT_PASSWORD`
   - *(Opcional)* Si vols poder executar sessions contínues des de la web, canvia `SUREBET_ALLOW_CONTINUOUS=true` al mateix `.env`.
   - Et preguntarà si vols activar l'inici automàtic amb Windows (`S/N`).
3. Fes doble clic a **`iniciar_agent.bat`**.

## 3. Ús diari
- **Connectar el PC:** doble clic a `iniciar_agent.bat` (o automàtic en engegar Windows si vas triar `S`).
- **Aturar-lo localment en qualsevol moment:** doble clic a `aturar_agent.bat` o `Ctrl+C` a la finestra.
- Des de la web, tant tu com en Fortià podreu seleccionar **PC Lofish** o **PC Fortià** i iniciar o aturar cerques.

@echo off
cd /d "%~dp0"
echo ============================================================
echo   SurebetMonitor - Instal.lacio rapida (PC Lofish)
echo ============================================================
where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] No s'ha trobat Python al PATH.
    echo Instal.la Python 3.11+ des de python.org marcant "Add Python to PATH".
    pause
    exit /b 1
)
if not exist ".venv\Scripts\python.exe" (
    echo [1/4] Creant entorn virtual Python .venv...
    python -m venv .venv
)
echo [2/4] Instal.lant dependencies...
call ".venv\Scripts\activate.bat"
python -m pip install --upgrade pip >nul 2>&1
pip install -q -r requirements.txt

if not exist ".env" (
    echo [3/4] Creant .env des de .env.example...
    copy ".env.example" ".env" >nul
    echo.
    echo [!] IMPORTANT: Ara s'obrira el fitxer .env al Bloc de Notes.
    echo     Omple SUPABASE_URL, SUPABASE_PUBLISHABLE_KEY,
    echo     SUPABASE_AGENT_EMAIL i SUPABASE_AGENT_PASSWORD, i desa'l.
    notepad ".env"
) else (
    echo [3/4] .env ja existeix; es conserva.
)

set /p AUTOSTART="[4/4] Vols activar l'inici automatic amb Windows? (S/N): "
if /I "%AUTOSTART%"=="S" (
    powershell -NoProfile -Command "$ws = New-Object -ComObject WScript.Shell; $s = $ws.CreateShortcut([Environment]::GetFolderPath('Startup') + '\SurebetMonitorAgent.lnk'); $s.TargetPath = '%~dp0iniciar_agent.bat'; $s.WorkingDirectory = '%~dp0'; $s.Save()"
    echo Acces directe creat a la carpeta d'Inici de Windows.
)

echo ============================================================
echo   Instal.lacio completada!
echo   Fes doble clic a iniciar_agent.bat per connectar PC Lofish.
echo ============================================================
pause

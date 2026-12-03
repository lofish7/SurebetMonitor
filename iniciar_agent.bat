@echo off
cd /d "%~dp0"
echo ============================================================
echo   SurebetMonitor - Agent Local (Control Web via Supabase)
echo ============================================================
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -u agent_runner.py
) else (
    python -u agent_runner.py
)
pause

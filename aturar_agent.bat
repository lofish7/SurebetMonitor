@echo off
cd /d "%~dp0"
if not exist "data" mkdir "data"
echo stop > "data\agent.stop"
echo S'ha enviat el senyal d'aturada neta a SurebetMonitor Agent.
echo Espera uns segons mentre es tanca el proces fill...
timeout /t 3 /nobreak >nul

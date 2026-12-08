@echo off
REM Lokalny runner PerelkiGemini (Windows).
REM Uzycie:  scripts\run_local.bat --once
REM          scripts\run_local.bat --seed     (pierwszy raz)
REM Harmonogram zadan Windows: co 15 min, program:
REM   <folder-repo>\.venv\Scripts\pythonw.exe, argumenty: scripts\run_local.py --once,
REM   katalog roboczy: <folder-repo>.
cd /d "%~dp0.."
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" scripts\run_local.py %*
) else (
    python scripts\run_local.py %*
)

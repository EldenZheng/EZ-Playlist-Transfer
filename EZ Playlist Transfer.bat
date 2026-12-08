@echo off
rem Double-click to open the app. The first time, this also installs what it needs.
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    echo Installing. This happens only once and takes about a minute...
    python -m venv .venv || goto failed
)
".venv\Scripts\python.exe" -c "import spotipy, ytmusicapi, rapidfuzz, tqdm" 2>nul || ".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto failed
start "" ".venv\Scripts\pythonw.exe" migrate.py
exit /b

:failed
echo.
echo Could not install. Python 3.10 or newer is needed: https://www.python.org/downloads/
pause

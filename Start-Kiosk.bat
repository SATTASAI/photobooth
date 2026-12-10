@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  py -3.12 -m venv .venv
  if errorlevel 1 goto error
)
if not exist "kiosk-settings.json" (
  ".venv\Scripts\python.exe" -m pip install -r requirements-kiosk.txt
  if errorlevel 1 goto error
  ".venv\Scripts\python.exe" configure_kiosk.py
  if errorlevel 1 goto error
)
".venv\Scripts\python.exe" kiosk.py
if errorlevel 1 goto error
exit /b 0
:error
echo Could not start Photo Booth. See README.md for setup.
pause
exit /b 1

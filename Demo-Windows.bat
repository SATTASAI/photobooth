@echo off
setlocal
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  py -3.12 -m venv .venv
  if errorlevel 1 goto error
)
".venv\Scripts\python.exe" -m pip install -r requirements-server.txt -r requirements-kiosk.txt
if errorlevel 1 goto error
".venv\Scripts\python.exe" run_demo.py
if errorlevel 1 goto error
exit /b 0
:error
echo Could not start the demo. Install Python 3.12 for Windows with Tcl/Tk and the Python launcher.
pause
exit /b 1

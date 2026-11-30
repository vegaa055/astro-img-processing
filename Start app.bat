@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
  echo The .venv folder is missing. Create it and install requirements.txt first.
  pause
  exit /b 1
)
".venv\Scripts\python.exe" -m app
pause

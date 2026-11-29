@echo off
REM Always use the project venv + pythonw (no black console window).
cd /d "%~dp0"
if not exist "%~dp0.venv\Scripts\pythonw.exe" (
  echo Missing .venv — create it first:
  echo   py -3.11 -m venv .venv
  echo   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
  pause
  exit /b 1
)
start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0shot_timer.py" --xbox-macro
exit /b 0

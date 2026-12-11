@echo off
rem Start the bid platform so other devices on your network (e.g. the MacBook) can open it.
rem Requires APP_PASSWORD in .env. Double-click this file instead of start.bat.
setlocal
cd /d "%~dp0"

if not exist .env copy local.env .env >nul

if not exist .venv (
  echo First run: setting up, this takes a minute...
  py -3 -m venv .venv 2>nul || python -m venv .venv
  if errorlevel 1 (
    echo Python 3 was not found. Install it from https://www.python.org/downloads/ ^(tick "Add python.exe to PATH"^), then run this again.
    pause
    exit /b 1
  )
  .venv\Scripts\python -m pip install -q -r requirements.txt
)

if not exist bidplatform.db (
  .venv\Scripts\python -m bidplatform.cli import-snapshot data\raw_invites.psv
)

.venv\Scripts\python -m bidplatform.cli lan-check --port 8000
if errorlevel 1 (
  pause
  exit /b 1
)

echo If Windows asks whether to allow Python on networks, choose Private networks only.
set BIDPLATFORM_SUPERVISED=1
:run
.venv\Scripts\python -m pip install -q --disable-pip-version-check -r requirements.txt
.venv\Scripts\python -m bidplatform.cli backup
.venv\Scripts\python -m bidplatform.cli serve --host 0.0.0.0 --port 8000
if %errorlevel%==3 (
  echo.
  echo Restarting the board...
  goto run
)

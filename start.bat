@echo off
rem Start the bid platform on this Windows computer. Double-click this file, or run it from a terminal.
rem First run installs everything and loads the Bid Board snapshot; later runs just start the app.
rem Settings > Restart the board stops the app and this script starts it again (exit code 3).
setlocal
cd /d "%~dp0"

rem Local settings (database here, files in ..\Projects). Edit .env to change them.
if not exist .env copy local.env .env >nul

if not exist .venv (
  echo First run: setting up, this takes a minute...
  py -3 -m venv .venv 2>nul || python -m venv .venv
  if errorlevel 1 (
    echo Python 3 was not found. Install it from https://www.python.org/downloads/ ^(tick "Add python.exe to PATH"^), then run this again.
    pause
    exit /b 1
  )
)

if not exist bidplatform.db (
  .venv\Scripts\python -m pip install -q --disable-pip-version-check -r requirements.txt
  .venv\Scripts\python -m bidplatform.cli import-snapshot data\raw_invites.psv
)

set BIDPLATFORM_SUPERVISED=1
:run
rem Install any new packages (instant when nothing changed).
.venv\Scripts\python -m pip install -q --disable-pip-version-check -r requirements.txt

rem Back up the database (here and to the off-site folder set on the Backups page).
rem The board also makes a backup every day while it runs.
.venv\Scripts\python -m bidplatform.cli backup

echo Bid board: http://localhost:8000   (close this window or press Ctrl+C to stop)
if not defined OPENED (
  start "" http://localhost:8000
  set OPENED=1
)
.venv\Scripts\python -m bidplatform.cli serve --host 127.0.0.1 --port 8000
if %errorlevel%==3 (
  echo.
  echo Restarting the board...
  goto run
)

#!/bin/bash
# Start the bid platform on this Mac. Run from Terminal:  bash start.sh
# First run installs everything and loads the Bid Board snapshot; later runs just start the app.
set -e
cd "$(dirname "$0")"

# Local settings (database here, files in ../Projects). Edit .env to change them.
[ -f .env ] || cp local.env .env

if [ ! -d .venv ]; then
  echo "First run: setting up (takes a minute)..."
  python3 -m venv .venv
  ./.venv/bin/pip install -q -r requirements.txt
fi

if [ ! -f bidplatform.db ]; then
  ./.venv/bin/python -m bidplatform.cli import-snapshot data/raw_invites.psv
fi

echo "Bid board: http://localhost:8000   (Ctrl+C to stop)"
( sleep 3 && open http://localhost:8000 ) &
export BIDPLATFORM_SUPERVISED=1
set +e
while true; do
  ./.venv/bin/pip install -q --disable-pip-version-check -r requirements.txt
  ./.venv/bin/python -m bidplatform.cli backup
  ./.venv/bin/python -m bidplatform.cli serve --host 127.0.0.1 --port 8000
  [ $? -eq 3 ] || break      # Settings > Restart the board exits with 3: start again
  echo "Restarting the board..."
done

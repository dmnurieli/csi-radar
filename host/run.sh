#!/usr/bin/env bash
# Create (if needed) the host venv and launch the radar GUI.
# The board starts its own Wi-Fi (CSI-RADAR / csiradar1). Join that
# from a phone first — there is no WIFI console command.
# Examples:
#   ./run.sh --sim
#   ./run.sh --sim --headless --seconds 3
#   ./run.sh                  # live USB, auto-detect /dev/cu.usbmodem*
#   ./run.sh --port /dev/cu.usbmodemXXXX
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
cd "$HERE"
if [ ! -x "$HERE/.venv/bin/python" ]; then
  # pygame has wheels for 3.12/3.14; prefer 3.12 for consistency.
  PY=python3
  if command -v python3.12 >/dev/null 2>&1; then
    PY=python3.12
  fi
  "$PY" -m venv "$HERE/.venv"
  "$HERE/.venv/bin/pip" install --upgrade pip
  "$HERE/.venv/bin/pip" install -r "$HERE/requirements.txt"
fi
exec "$HERE/.venv/bin/python" "$HERE/radar.py" "$@"

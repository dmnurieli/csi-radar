#!/usr/bin/env bash
# Flash the CSI body-radar firmware to the Flipper Wi-Fi Dev Board (ESP32-S2).
# Board must be in DOWNLOAD mode: hold BOOT, tap RESET, release BOOT.
# Do not run this unless you intend to reflash the board. It only writes
# flash over USB; it does not transmit over the air.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
FW="$ROOT/firmware"
VENV_ROOT="$ROOT"

if [ ! -f "$FW/csi_radar.bin" ] || [ ! -f "$FW/bootloader.bin" ] || [ ! -f "$FW/partition-table.bin" ]; then
  echo "Firmware images not found in $FW"
  echo "Run:  $FW/build.sh"
  exit 1
fi

if [ -f "$VENV_ROOT/.venv/bin/activate" ]; then
  # shellcheck disable=SC1091
  source "$VENV_ROOT/.venv/bin/activate"
elif [ -f "$ROOT/../.venv/bin/activate" ]; then
  # shellcheck disable=SC1091
  source "$ROOT/../.venv/bin/activate"
fi
if ! command -v esptool >/dev/null 2>&1 && ! command -v esptool.py >/dev/null 2>&1; then
  echo "esptool not found. Activate $VENV_ROOT/.venv or pip install esptool."
  exit 1
fi
ESPTOOL="$(command -v esptool || true)"
if [ -z "$ESPTOOL" ]; then
  ESPTOOL="$(command -v esptool.py)"
fi

# The CDC port name changes across replugs/reboots (cu.usbmodem01,
# cu.usbmodem2101, ...). Auto-detect unless a port was passed in.
PORT="${1:-}"
PORTS=()
while IFS= read -r p; do
  PORTS+=("$p")
done < <(ls /dev/cu.usbmodem* 2>/dev/null | grep -v blackmagic || true)

if [ -n "$PORT" ]; then
  if [ ! -e "$PORT" ]; then
    echo "Port $PORT does not exist."
    if [ ${#PORTS[@]} -gt 0 ]; then
      echo "Currently visible USB-CDC ports:"
      printf '  %s\n' "${PORTS[@]}"
    else
      echo "No /dev/cu.usbmodem* ports are visible right now."
    fi
    exit 1
  fi
else
  if [ ${#PORTS[@]} -eq 0 ]; then
    echo "No download-mode port found (looked at /dev/cu.usbmodem*)."
    echo "Put the board in download mode (hold BOOT, tap RESET, release BOOT) and retry."
    echo "If it is already plugged in, run:  ls /dev/cu.usbmodem*"
    exit 1
  fi
  PORT="${PORTS[0]}"
  if [ ${#PORTS[@]} -gt 1 ]; then
    echo "Multiple USB-CDC ports found:"
    printf '  %s\n' "${PORTS[@]}"
    echo "Using $PORT — pass a different one as:  $0 /dev/cu.usbmodemXXXX"
  fi
fi

BOOT_OFF=0x1000
PART_OFF=0x8000
APP_OFF=0x10000
if [ -f "$FW/flasher_args.json" ]; then
  BOOT_OFF=$(python3 -c "import json; print(json.load(open('$FW/flasher_args.json'))['bootloader']['offset'])")
  PART_OFF=$(python3 -c "import json; print(json.load(open('$FW/flasher_args.json'))['partition-table']['offset'])")
  APP_OFF=$(python3 -c "import json; print(json.load(open('$FW/flasher_args.json'))['app']['offset'])")
fi

echo "Flashing CSI standalone firmware via $PORT ..."
echo "  bootloader         $BOOT_OFF  $FW/bootloader.bin"
echo "  partition-table    $PART_OFF  $FW/partition-table.bin"
echo "  csi_radar          $APP_OFF  $FW/csi_radar.bin"
"$ESPTOOL" --chip esp32s2 --port "$PORT" --baud 921600 --before default-reset --after hard-reset \
  write-flash -z --flash-mode dio --flash-freq 80m --flash-size 4MB \
  "$BOOT_OFF" "$FW/bootloader.bin" \
  "$PART_OFF" "$FW/partition-table.bin" \
  "$APP_OFF"  "$FW/csi_radar.bin"
echo "Done. After reboot the board starts its own Wi-Fi named CSI-RADAR"
echo "(password: csiradar1). It never joins your home network."
echo "Join CSI-RADAR from a phone (easiest — leaves this Mac on USB for the viewer),"
echo "then run:  $ROOT/host/run.sh"
echo "If the viewer cannot open the port, quit any leftover screen/GUI session first."

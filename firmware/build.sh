#!/usr/bin/env bash
# Rebuild the ESP32-S2 CSI body-radar firmware (standalone SoftAP) and
# copy flash images here. No Wi-Fi credentials — the board starts its
# own AP (SSID CSI-RADAR) and never joins another network.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SRC="$SCRIPT_DIR/src"
OUT="$SCRIPT_DIR"
HARDWARE_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
IDF_PATH="${IDF_PATH:-$HARDWARE_ROOT/tools/esp-idf}"

if [ ! -f "$IDF_PATH/export.sh" ]; then
  echo "ESP-IDF not found at $IDF_PATH"
  echo "Install v5.5.6 (esp32s2 target) there, or set IDF_PATH."
  exit 1
fi

# Prefer Python 3.12 — the Mac's default python3 is 3.15, which is past
# ESP-IDF v5.5's usual support window.
if [ -x /opt/homebrew/bin/python3.12 ]; then
  mkdir -p /tmp/py312bin
  ln -sfn /opt/homebrew/bin/python3.12 /tmp/py312bin/python3
  ln -sfn /opt/homebrew/bin/python3.12 /tmp/py312bin/python
  export PATH="/tmp/py312bin:/opt/homebrew/bin:$PATH"
fi

# The IDF venv on this machine is already installed (used to build this
# firmware earlier today). export.sh otherwise wants a constraints file
# that pins older package versions than this venv has (esptool 5.6, etc.).
# IDF_PYTHON_CHECK_CONSTRAINTS=0 is the documented self-managed-env flag.
export IDF_PYTHON_CHECK_CONSTRAINTS=0

# export.sh is meant to be sourced from a login-like environment.
set +u
# shellcheck disable=SC1091
source "$IDF_PATH/export.sh"
set -u

cd "$SRC"

# set-target wipes sdkconfig; only run when missing or wrong chip.
NEED_TARGET=0
if [ ! -f sdkconfig ]; then
  NEED_TARGET=1
elif ! grep -q 'CONFIG_IDF_TARGET="esp32s2"' sdkconfig; then
  NEED_TARGET=1
fi
if [ "$NEED_TARGET" = 1 ]; then
  echo "idf.py set-target esp32s2"
  idf.py set-target esp32s2
fi

idf.py build

BUILD="$SRC/build"
APP_BIN="$BUILD/csi_radar.bin"
if [ ! -f "$APP_BIN" ]; then
  echo "Build succeeded but csi_radar.bin was not found in $BUILD"
  ls -la "$BUILD"/*.bin 2>/dev/null || true
  exit 1
fi

cp -f "$BUILD/bootloader/bootloader.bin" "$OUT/bootloader.bin"
if [ -f "$BUILD/partition_table/partition-table.bin" ]; then
  cp -f "$BUILD/partition_table/partition-table.bin" "$OUT/partition-table.bin"
elif [ -f "$BUILD/partition-table.bin" ]; then
  cp -f "$BUILD/partition-table.bin" "$OUT/partition-table.bin"
else
  echo "partition-table.bin not found"
  exit 1
fi
cp -f "$APP_BIN" "$OUT/csi_radar.bin"
if [ -f "$BUILD/flasher_args.json" ]; then
  cp -f "$BUILD/flasher_args.json" "$OUT/flasher_args.json"
fi

FLASH_MODE=$(python3 -c "import json; print(json.load(open('$BUILD/flasher_args.json')).get('flash_settings',{}).get('flash_mode','dio'))")
FLASH_FREQ=$(python3 -c "import json; print(json.load(open('$BUILD/flasher_args.json')).get('flash_settings',{}).get('flash_freq','80m'))")
FLASH_SIZE=$(python3 -c "import json; print(json.load(open('$BUILD/flasher_args.json')).get('flash_settings',{}).get('flash_size','4MB'))")
BOOT_OFF=$(python3 -c "import json; print(json.load(open('$BUILD/flasher_args.json'))['bootloader']['offset'])")
PART_OFF=$(python3 -c "import json; print(json.load(open('$BUILD/flasher_args.json'))['partition-table']['offset'])")
APP_OFF=$(python3 -c "import json; print(json.load(open('$BUILD/flasher_args.json'))['app']['offset'])")

esptool --chip esp32s2 merge-bin \
  -o "$OUT/csi_radar_merged.bin" \
  --flash-mode "$FLASH_MODE" --flash-freq "$FLASH_FREQ" --flash-size "$FLASH_SIZE" \
  "$BOOT_OFF" "$OUT/bootloader.bin" \
  "$PART_OFF" "$OUT/partition-table.bin" \
  "$APP_OFF" "$OUT/csi_radar.bin"

python3 - "$OUT" "$BOOT_OFF" "$PART_OFF" "$APP_OFF" << 'ENDCHECK'
import os, sys
out, boot, part, app = sys.argv[1:]

def sz(name):
    return os.path.getsize(os.path.join(out, name))

def magic(name, offset=0):
    with open(os.path.join(out, name), "rb") as f:
        f.seek(offset)
        b = f.read(1)
    return b[0] if b else None

print("Build complete. Images in", out)
print("  bootloader.bin        %8d bytes  @ %s" % (sz("bootloader.bin"), boot))
print("  partition-table.bin   %8d bytes  @ %s" % (sz("partition-table.bin"), part))
print("  csi_radar.bin         %8d bytes  @ %s  magic=0x%02X" % (sz("csi_radar.bin"), app, magic("csi_radar.bin")))
def parse_off(s):
    return int(str(s), 16) if str(s).lower().startswith("0x") else int(s)

app_off = parse_off(app)
merged_app = magic("csi_radar_merged.bin", app_off)
print("  csi_radar_merged.bin  %8d bytes  (flash at 0x0)  app-magic@%s=0x%02X" % (sz("csi_radar_merged.bin"), app, merged_app))
if magic("csi_radar.bin") != 0xE9 or merged_app != 0xE9:
    raise SystemExit("ERROR: app image does not start with ESP32 magic 0xE9")
ENDCHECK

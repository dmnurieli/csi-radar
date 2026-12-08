#!/usr/bin/env bash
# Restore a USB-CDC Marauder build on the Flipper Wi-Fi Dev Board.
# Board must be in DOWNLOAD mode: hold BOOT, tap RESET, release BOOT.
#
# This repo does not ship Marauder binaries. Point MARAUDER_FLASH at the
# flash script from https://github.com/dmnurieli/marauder-build-notes
# (or your own), e.g.:
#   MARAUDER_FLASH=/path/to/flash-marauder-usbcdc.sh ./flash-back-marauder.sh
set -euo pipefail
if [ -z "${MARAUDER_FLASH:-}" ]; then
  echo "Set MARAUDER_FLASH to your USB-CDC Marauder flash script." >&2
  echo "See https://github.com/dmnurieli/marauder-build-notes" >&2
  exit 1
fi
if [ ! -x "$MARAUDER_FLASH" ]; then
  echo "Not executable: $MARAUDER_FLASH" >&2
  exit 1
fi
echo "Flashing Marauder USB-CDC build (reverting CSI firmware)..."
exec "$MARAUDER_FLASH" "$@"

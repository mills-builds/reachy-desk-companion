#!/usr/bin/env bash
# Fetch the SEENGREAT ESP32-C6 e-Paper Driver Board demo drivers & bitmap fonts
# needed to compile epd_companion/epd_companion.ino (not redistributed in this repository).
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SKETCH_DIR="$HERE/epd_companion"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

DEMO_URL="${SEENGREAT_DEMO_URL:-https://seengreat.com/wiki/198/esp32c6-e-paper-driver-board}"
ZIP_PATH="${1:-}"

if [ -z "$ZIP_PATH" ]; then
  echo "Usage: $0 /path/to/ESP32-C6-Demo-Codes.zip"
  echo ""
  echo "Download the ESP32-C6 E-Paper Driver Board Arduino demo archive from:"
  echo "  $DEMO_URL"
  echo "Then re-run this script with the path to the downloaded zip."
  exit 1
fi

unzip -q "$ZIP_PATH" -d "$TMP"
SRC_DIR="$(find "$TMP" -type d -name 'epd_7inch5_bw' | head -n 1)"
if [ -z "$SRC_DIR" ]; then
  echo "Could not find epd_7inch5_bw/ inside $ZIP_PATH" >&2
  exit 2
fi

REQUIRED=(epd_7inch5_bw.cpp epd_7inch5_bw.h epd_gui.cpp epd_gui.h fonts.h font8.cpp font12.cpp font16.cpp font20.cpp font24.cpp)
OPTIONAL=(adc_bat.cpp adc_bat.h sd_card.cpp sd_card.h)

MISSING=()
for f in "${REQUIRED[@]}"; do
  if [ ! -f "$SRC_DIR/$f" ]; then
    MISSING+=("$f")
  fi
done
if [ "${#MISSING[@]}" -gt 0 ]; then
  echo "Missing required vendor driver files in $SRC_DIR: ${MISSING[*]}" >&2
  exit 3
fi

mkdir -p "$SKETCH_DIR"
for f in "${REQUIRED[@]}" "${OPTIONAL[@]}"; do
  if [ -f "$SRC_DIR/$f" ]; then
    cp "$SRC_DIR/$f" "$SKETCH_DIR/$f"
    echo "Copied $f -> $SKETCH_DIR/$f"
  fi
done

echo "Done. Compile with:"
echo "  arduino-cli compile --fqbn esp32:esp32:esp32c6:CDCOnBoot=cdc --output-dir $HERE/build $SKETCH_DIR"

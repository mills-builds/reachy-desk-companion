#!/usr/bin/env bash
# Install and load host services (memory + e-ink) on macOS using rendered launchd plists.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
MODE="all"
if [ "${1:-}" = "--memory-only" ]; then MODE="memory"; fi
if [ "${1:-}" = "--eink-only" ]; then MODE="eink"; fi

if [ ! -f "$REPO/config.yaml" ]; then
  echo "Missing $REPO/config.yaml. Copy config.example.yaml, edit it, and run scripts/render_templates.py first." >&2
  exit 1
fi

python3 "$REPO/scripts/render_templates.py" --config "$REPO/config.yaml"
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/.reachy-memory/logs" "$HOME/.reachy-eink/logs"

install_memory() {
  echo "==> Setting up memory-architecture venv"
  python3 -m venv "$REPO/memory-architecture/.venv"
  "$REPO/memory-architecture/.venv/bin/pip" install -q --upgrade pip numpy
  for p in com.reachy.memory.plist com.reachy.memory-flush.plist; do
    cp "$REPO/memory-architecture/launchd/$p" "$HOME/Library/LaunchAgents/$p"
    launchctl unload "$HOME/Library/LaunchAgents/$p" 2>/dev/null || true
    launchctl load "$HOME/Library/LaunchAgents/$p"
  done
  echo "Memory launchd agents loaded."
}

install_eink() {
  echo "==> Setting up eink-companion host venv"
  python3 -m venv "$REPO/eink-companion/host/.venv"
  "$REPO/eink-companion/host/.venv/bin/pip" install -q --upgrade pip -r "$REPO/eink-companion/host/requirements.txt"
  for p in com.reachy.eink-display.plist com.reachy.eink-morning-list.plist; do
    cp "$REPO/eink-companion/host/launchd/$p" "$HOME/Library/LaunchAgents/$p"
    launchctl unload "$HOME/Library/LaunchAgents/$p" 2>/dev/null || true
    launchctl load "$HOME/Library/LaunchAgents/$p"
  done
  echo "E-ink launchd agents loaded."
}

[ "$MODE" = "all" ] || [ "$MODE" = "memory" ] && install_memory
[ "$MODE" = "all" ] || [ "$MODE" = "eink" ] && install_eink
echo "Host installation complete."

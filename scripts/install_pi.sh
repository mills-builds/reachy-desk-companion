#!/usr/bin/env bash
# Deploy Reachy Desk Companion modules & patches to Reachy Mini Wireless over SSH.
# Requires passwordless SSH key auth (BatchMode=yes) and NOPASSWD sudo on the Pi
# for installing /etc/systemd/system units.
#
# Usage:
#   bash scripts/install_pi.sh --host reachy-mini.local --dry-run
#   bash scripts/install_pi.sh --host reachy-mini.local --apply
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
HOST="reachy-mini.local"
USER_NAME="pollen"
MODE="dry-run"

while [ "$#" -gt 0 ]; do
  case "$1" in
    --host) HOST="$2"; shift 2 ;;
    --user) USER_NAME="$2"; shift 2 ;;
    --dry-run) MODE="dry-run"; shift ;;
    --apply) MODE="apply"; shift ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=8)
ssh_() { ssh "${SSH_OPTS[@]}" "$USER_NAME@$HOST" "$@"; }

echo "==> 1. Checking SSH connectivity to $USER_NAME@$HOST"
ssh_ 'echo "Connected to $(hostname) as $(whoami)"'

echo "==> 2. Checking Reachy is asleep before touching files"
STATUS="$(ssh_ 'curl -s -m 5 http://127.0.0.1:8000/api/apps/current-app-status' || true)"
echo "current-app-status: $STATUS"
if [ "$STATUS" != "null" ]; then
  echo "ERROR: Reachy appears awake (status=$STATUS). Put Reachy to sleep first." >&2
  exit 3
fi

echo "==> 3. Staging bundle to /tmp/reachy_desk_companion_stage on Pi"
TMP_TGZ="$(mktemp /tmp/rdc_XXXXXX.tgz)"
trap 'rm -f "$TMP_TGZ"' EXIT
tar -czf "$TMP_TGZ" -C "$REPO" wake-word voice-and-personality memory-architecture/robot eink-companion/robot tools/timer patches
scp -q "${SSH_OPTS[@]}" "$TMP_TGZ" "$USER_NAME@$HOST:/tmp/rdc_stage.tgz"

ssh_ bash -s -- "$MODE" "$USER_NAME" <<'REMOTE'
set -euo pipefail
MODE="$1"
USER_NAME="$2"
STAGE=/tmp/reachy_desk_companion_stage
rm -rf "$STAGE" && mkdir -p "$STAGE"
tar -xzf /tmp/rdc_stage.tgz -C "$STAGE"
rm -f /tmp/rdc_stage.tgz

# Auto-detect installed conversation app path in /venvs/apps_venv
PKG="$(/venvs/apps_venv/bin/python -c 'import reachy_mini_conversation_app, pathlib; print(pathlib.Path(reachy_mini_conversation_app.__file__).parent)')"
echo "Detected conversation app: $PKG"

echo "==> 4. Patch check ($MODE)"
if [ "$MODE" = "dry-run" ]; then
  python3 "$STAGE/patches/apply_patches.py" --target "$PKG" --dry-run
  echo "Dry-run succeeded. Re-run with --apply to deploy."
  exit 0
fi

python3 "$STAGE/patches/apply_patches.py" --target "$PKG"

echo "==> 5. Deploying profile, external tools, bridge venv, and wake-word"
mkdir -p ~/reachy_brains/external_profiles/desk_companion ~/reachy_brains/external_tools ~/reachy_brains/bridge ~/.config/reachy_wake_app ~/.config/systemd/user ~/.config/reachy_mini/conversation_app
cp "$STAGE/voice-and-personality/profile/desk_companion/profile.md" ~/reachy_brains/external_profiles/desk_companion/profile.md
cp "$STAGE/voice-and-personality/tools/"*.py ~/reachy_brains/external_tools/
for mf in _reachy_memory_client.py recall_memory.py remember_now.py forget_memory.py; do
  cp "$STAGE/memory-architecture/robot/$mf" ~/reachy_brains/external_tools/
done
cp "$STAGE/eink-companion/robot/screen.py" ~/reachy_brains/external_tools/
cp "$STAGE/tools/timer/"*.py ~/reachy_brains/external_tools/
cp "$STAGE/voice-and-personality/bridge/"*.py ~/reachy_brains/bridge/
cp "$STAGE/voice-and-personality/systemd/gemini-bridge.service" ~/.config/systemd/user/gemini-bridge.service

# Create bridge venv if missing
if [ ! -x ~/reachy_brains/venv/bin/python ]; then
  python3 -m venv ~/reachy_brains/venv
fi
# Always reconcile dependencies (a venv left half-provisioned by a failed pip run gets repaired).
~/reachy_brains/venv/bin/python -m pip install -q --upgrade pip google-genai websockets numpy
~/reachy_brains/venv/bin/python -c 'import google.genai, websockets, numpy' 

# Ensure wake-word runtime dependencies exist in apps_venv
/venvs/apps_venv/bin/python -c 'import numpy, onnxruntime' 2>/dev/null || /venvs/apps_venv/bin/pip install -q numpy onnxruntime
[ -f ~/.config/reachy_wake_app/config.json ] || cp "$STAGE/wake-word/config.example.json" ~/.config/reachy_wake_app/config.json
/venvs/apps_venv/bin/pip install -q --no-deps --no-build-isolation "$STAGE/wake-word"

# Set custom profile in conversation_app .env if not already configured
CONV_ENV=~/.config/reachy_mini/conversation_app/.env
touch "$CONV_ENV"
if grep -q '^REACHY_MINI_CUSTOM_PROFILE=' "$CONV_ENV"; then
  CUR_PROFILE="$(grep '^REACHY_MINI_CUSTOM_PROFILE=' "$CONV_ENV" | tail -n 1 | cut -d= -f2-)"
  if [ "$CUR_PROFILE" != "desk_companion" ]; then
    echo "WARN: $CONV_ENV selects REACHY_MINI_CUSTOM_PROFILE=$CUR_PROFILE (left unchanged). Set it to desk_companion to use this repo's profile."
  fi
elif [ -s "$CONV_ENV" ] && [ -n "$(tail -c 1 "$CONV_ENV")" ]; then
  printf '\nREACHY_MINI_CUSTOM_PROFILE=desk_companion\n' >> "$CONV_ENV"
else
  echo 'REACHY_MINI_CUSTOM_PROFILE=desk_companion' >> "$CONV_ENV"
fi

# Install system units (render User/Home if non-pollen user)
sudo mkdir -p /etc/systemd/system/reachy-mini-daemon.service.d
sed "s|/home/pollen|$HOME|g" "$STAGE/voice-and-personality/systemd/brains.conf" | sudo tee /etc/systemd/system/reachy-mini-daemon.service.d/brains.conf >/dev/null
sed "s|^User=pollen|User=$USER_NAME|" "$STAGE/wake-word/systemd/reachy-wake-app.service" | sudo tee /etc/systemd/system/reachy-wake-app.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl restart reachy-mini-daemon.service
sudo systemctl enable reachy-wake-app.service
sudo systemctl restart reachy-wake-app.service  # restart so an upgraded install runs the new code
systemctl --user daemon-reload
sudo loginctl enable-linger "$USER" || true
systemctl --user enable gemini-bridge.service
systemctl --user restart gemini-bridge.service

rm -rf "$STAGE"
echo "Pi deployment complete."
REMOTE

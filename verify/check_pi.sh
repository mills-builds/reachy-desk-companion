#!/usr/bin/env bash
# Verify Pi services, daemon drop-in, external tool imports, profile, and patches over SSH.
set -euo pipefail

HOST="${1:-reachy-mini.local}"
USER_NAME="${2:-pollen}"

ssh -o BatchMode=yes -o ConnectTimeout=8 "$USER_NAME@$HOST" bash -s <<'REMOTE'
set -euo pipefail
echo "==> Wake-word service"
systemctl is-active reachy-wake-app.service
echo "==> Gemini bridge user service"
systemctl --user is-active gemini-bridge.service || echo "WARN: gemini-bridge.service not active (optional if using HF hosted realtime only)"
echo "==> Daemon drop-in"
test -f /etc/systemd/system/reachy-mini-daemon.service.d/brains.conf
grep -q 'REACHY_MINI_EXTERNAL_TOOLS_DIRECTORY' /etc/systemd/system/reachy-mini-daemon.service.d/brains.conf
echo "==> Profile & voice"
test -f ~/reachy_brains/external_profiles/desk_companion/profile.md
grep -q 'voice = "en-reachy_r"' ~/reachy_brains/external_profiles/desk_companion/profile.md
echo "==> External tools import check"
/venvs/apps_venv/bin/python - <<'PY'
import importlib.util, pathlib, sys
d = pathlib.Path.home() / "reachy_brains" / "external_tools"
sys.path.insert(0, str(d))
files = sorted(d.glob("*.py"))
assert files, "No external tools found"
for f in files:
    spec = importlib.util.spec_from_file_location(f.stem, f)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
print(f"OK: {len(files)} external tools imported cleanly.")
PY
echo "==> Conversation app patch markers"
/venvs/apps_venv/bin/python - <<'PY'
import pathlib, reachy_mini_conversation_app as app
root = pathlib.Path(app.__file__).parent
assert (root / "voice_catalog.py").is_file(), "Missing voice_catalog.py (PR 636)"
assert "hold_body_yaw" in (root / "moves.py").read_text(), "Missing hold-gaze patch in moves.py"
assert "_reachy_memory_brief" in (root / "prompts.py").read_text(), "Missing memory hook in prompts.py"
assert "_has_active_reachy_timers" in (root / "main.py").read_text(), "Missing timer sleep-lock in main.py"
assert "blocked_by_timer" in (root / "tools" / "go_to_sleep.py").read_text(), "Missing timer lock in go_to_sleep.py"
print("OK: All 4 patch groups verified in installed conversation app.")
PY
echo "ALL PI CHECKS PASSED."
REMOTE

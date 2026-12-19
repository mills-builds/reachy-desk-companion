# Patches for `reachy_mini_conversation_app` 1.3.1

All modifications to Pollen Robotics' `reachy_mini_conversation_app` (v1.3.1, Apache-2.0) are stored as clean, reviewable unified diffs rather than forked copies:

1. **`01-voice-en-reachy-r-pr636/`** — Hosted voice discovery & Robotic (`en-reachy_r`) language-following preset (upstream Pollen Robotics PR 636 by Andrés Marafioti, commit `78895a3`).
2. **`02-hold-gaze/`** — `moves.py.patch`: keeps head/body orientation where the last move left it instead of drifting back to rest.
3. **`03-memory-hooks/`** — `prompts.py.patch` (Tier 1 wake brief injection) and `console.py.combined.patch` (PR 636 voice resume + Tier 2/3 transcript hooks + `deps.handler` wiring).
4. **`04-timer-sleep-lock/`** — `main.py.patch`, `tools_core_tools.py.patch`, `tools_go_to_sleep.py.patch`: suppresses inactivity auto-sleep and `go_to_sleep` while any countdown timer is active, and enables proactive spoken timer expiry alerts.

## Applying Safely
```bash
# Dry-run first (modifies nothing)
python3 patches/apply_patches.py --target /venvs/apps_venv/lib/python3.12/site-packages/reachy_mini_conversation_app --dry-run

# Apply (creates *.orig backups automatically; idempotent)
python3 patches/apply_patches.py --target /venvs/apps_venv/lib/python3.12/site-packages/reachy_mini_conversation_app
```

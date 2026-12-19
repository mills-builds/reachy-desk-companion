# Voice, Personality, Motion & Vision

- **`profile/desk_companion/profile.md`:** Clean, customizable personality template using Pollen's Robotic voice (`en-reachy_r`). Edit the `## IDENTITY` section with your name and projects.
- **`tools/`:**
  - `look.py`, `look_at.py`, `scan.py`, `gesture.py`, `get_pose.py`, `stop_moving.py`, `reachy_motion_common.py` — precision head/body/antenna motion and on-demand visual targeting.
  - `think_hard.py` — escalated reasoning tool (routes complex troubleshooting/planning to a stronger model via OpenRouter/Gemini).
- **`bridge/gemini_bridge.py`:** Local OpenAI-Realtime-protocol WebSocket bridge (`ws://127.0.0.1:8765/v1/realtime`) to Gemini Live, managed by `systemd/gemini-bridge.service`.
- **`systemd/brains.conf`:** Drop-in for `reachy-mini-daemon.service` pointing `REACHY_MINI_EXTERNAL_PROFILES_DIRECTORY` and `REACHY_MINI_EXTERNAL_TOOLS_DIRECTORY` at `~/reachy_brains/`.

## Enabling the `en-reachy_r` Robotic Voice
Apply `patches/01-voice-en-reachy-r-pr636/` via `patches/apply_patches.py` (or install Pollen's PR 636 commit `78895a3`) and set `voice = "en-reachy_r"` in `profile.md`.

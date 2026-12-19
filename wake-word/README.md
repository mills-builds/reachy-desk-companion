# Offline Wake Word (`reachy_wake_app`)

Always-on local *"Hey Reachy"* wake and *"go to sleep"* listener for Reachy Mini Wireless.

## Highlights
- Runs on the Pi via `openWakeWord` 0.6.0 + ONNX Runtime (no cloud calls for wake detection).
- **Wake model:** `hey_reachy.onnx`, default threshold `0.8` (`config.example.json`).
- **Sleep model:** `sleep_reachy_v2.onnx`, threshold `0.5`.
- **Cross-wake guard:** Holds a wake detection for 1.5 s and drops it if a sleep phrase arrives; ignores wakes for 3 s after sleep.
- **Timer sleep-lock:** Checks `/tmp/reachy_active_timers.json` and ignores sleep detections while a countdown timer is running.
- Reads the shared ALSA `dsnoop` device `reachymini_audio_src` from `~/.asoundrc`.

## Install
Handled automatically by `scripts/install_pi.sh`, or manually:
```bash
/venvs/apps_venv/bin/pip install --no-deps .
mkdir -p ~/.config/reachy_wake_app
cp config.example.json ~/.config/reachy_wake_app/config.json
sudo cp systemd/reachy-wake-app.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now reachy-wake-app
```

## Model Weights License
The Python source code is Apache-2.0. The bundled .onnx wake/sleep classifier weights were trained with openWakeWord's synthetic TTS + open background pipeline (no personal audio recordings) and should be treated as **CC BY-NC-SA 4.0 (non-commercial)**; see src/reachy_wake_app/models/LICENSE.md.

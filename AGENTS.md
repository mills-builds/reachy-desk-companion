# AGENTS.md — Agent-Facing Implementation Runbook

This repository is designed so an AI coding/ops agent can replicate the entire **Reachy Desk Companion** stack cleanly, deterministically, and without guesswork.

## Operating Rules for Agents
1. **Execute phases in strict order (Phase 0 → Phase 6).** Do not skip a phase's verification gate before moving on.
2. **Never commit or echo secrets.** Collect API keys (`GEMINI_API_KEY`, optional `OPENROUTER_API_KEY`) securely from the user and write them only to mode `600` files outside the git checkout.
3. **Never patch Reachy while the conversation app is awake.** Check `curl -s http://reachy-mini.local:8000/api/apps/current-app-status` and confirm it returns `null` before deploying to the Pi.
4. **Always back up before modifying Pi site-packages.** `patches/apply_patches.py` creates `.orig` backups automatically and is idempotent.
5. **Confirm every installed file and running service** using the scripts in `verify/`.

---

## Phase 0 — Prerequisites & Configuration

### Required inputs to collect from the user
Ask the user once for:
1. **Host LAN IP** (e.g. `192.168.1.50`) and host OS (macOS with `launchd`, or Linux with `systemd --user`).
2. **Vault path** (e.g. `~/reachy-vault` or an existing Obsidian vault path).
3. **API keys**: `GEMINI_API_KEY` (required for Gemini Live bridge, `look_at` vision, and e-ink drawings) and optional `OPENROUTER_API_KEY` (for `think_hard`).
4. **Reachy SSH access**: confirm key-based SSH (`ssh -o BatchMode=yes pollen@reachy-mini.local 'hostname'`) and `NOPASSWD` `sudo` work for installing `/etc/systemd/system/` units.
5. **Optional e-ink settings** (if e-ink hardware is connected): USB serial port (`EINK_PORT`, e.g. `/dev/cu.usbmodemXXXX` or `/dev/ttyACM0`) and optional weather coordinates (`REACHY_EINK_LAT`, `REACHY_EINK_LON`, `REACHY_EINK_TZ`).

### Repo sanity check
```bash
bash verify/check_repo.sh
```
**Expected:** Exit code `0` — all Python files compile, all shell scripts pass `bash -n`, all JSON files parse cleanly.

### Create local config & render templates
```bash
cp config.example.yaml config.yaml
# Edit config.yaml with the user's home_dir, repo_dir, vault_dir, and host lan_ip.
python3 scripts/render_templates.py --config config.yaml
```
**Expected:** Rendered launchd plists, systemd user units, and `morning_list.sh` written (all gitignored) with zero remaining `__HOME__`, `__REPO_DIR__`, or `__VAULT_DIR__` placeholders.

---

## Phase 1 — Host Memory Architecture (macOS or Linux)

1. Install Ollama and pull the local embedding model:
   ```bash
   ollama pull nomic-embed-text
   ```
2. Initialize the vault folder if the user does not have one yet:
   ```bash
   mkdir -p ~/reachy-vault
   cp -rn memory-architecture/sample-vault/Reachy ~/reachy-vault/
   ```
   Customize `~/reachy-vault/Reachy/wake-brief.md` with the user's name and active projects.
3. Install and start the memory service:
   - **macOS:** `bash scripts/install_mac.sh --memory-only`
   - **Linux:** create `memory-architecture/.venv` (`pip install numpy`), copy rendered `memory-architecture/systemd/reachy-memory.service` to `~/.config/systemd/user/`, and run `systemctl --user daemon-reload && systemctl --user enable --now reachy-memory.service`.
4. **Verify Phase 1:**
   ```bash
   bash verify/check_mac.sh --memory
   ```
   **Expected:** `http://127.0.0.1:8771/health` returns `200 OK`, `/brief` returns the wake brief text, and `/recall` returns ranked results.

---

## Phase 2 — E-Ink Companion Display & Stand (Optional if hardware not present)

### 2A. 3D-Printed Enclosure & v5 Stand
- Print the 4 STLs in `eink-companion/stand-3d-print/stl/` per `eink-companion/stand-3d-print/README.md`.
- Confirm DIP switches **S1** and **S2** on the SEENGREAT ESP32-C6 driver board are **ON**.

### 2B. Flash ESP32-C6 Firmware
1. Download the SEENGREAT ESP32-C6 demo archive from `https://seengreat.com/wiki/198/esp32c6-e-paper-driver-board`.
2. Extract the vendor driver files into `eink-companion/firmware/`:
   ```bash
   bash eink-companion/firmware/fetch_vendor_drivers.sh /path/to/ESP32-C6-Demo-Codes.zip
   ```
3. Compile & flash over USB-C:
   ```bash
   arduino-cli compile --fqbn esp32:esp32:esp32c6:CDCOnBoot=cdc --output-dir eink-companion/firmware/build eink-companion/firmware/epd_companion
   arduino-cli upload -p <SERIAL_PORT> --fqbn esp32:esp32:esp32c6:CDCOnBoot=cdc --input-dir eink-companion/firmware/build
   ```

### 2C. Install E-Ink Host Service & Open Font
1. Ensure at least one open-licensed TTF font (`Inter`, `DejaVuSans`, or `LiberationSans`) is installed (e.g. `brew install --cask font-inter` or `apt install fonts-dejavu-core`).
2. Save `GEMINI_API_KEY=...` into `~/.config/reachy-eink/gemini.env` (mode `600`).
3. Set `EINK_PORT` in the rendered launchd plist / systemd unit if needed (e.g. `/dev/cu.usbmodemXXXX` or `/dev/ttyACM0`).
4. Start the display service:
   - **macOS:** `bash scripts/install_mac.sh --eink-only`
   - **Linux:** create `eink-companion/host/.venv` (`pip install -r requirements.txt`), copy rendered `eink-companion/host/systemd/reachy-eink-display.service` to `~/.config/systemd/user/`, and run `systemctl --user daemon-reload && systemctl --user enable --now reachy-eink-display.service`.
5. **Verify Phase 2:**
   ```bash
   bash verify/check_mac.sh --eink
   ```
   **Expected:** `http://127.0.0.1:8770/health` returns `200 OK`.

---

## Phase 3 — Reachy Pi: Dry-Run Conversation App Patches

1. Confirm Reachy is asleep:
   ```bash
   curl -s http://reachy-mini.local:8000/api/apps/current-app-status
   ```
   **Expected:** `null`.
2. Dry-run the patches on the Pi first:
   ```bash
   bash scripts/install_pi.sh --host reachy-mini.local --dry-run
   ```
   **Expected:** Every patch reports `dry-run-ok` or `already-applied`.

---

## Phase 4 — Reachy Pi: Deploy Wake Word, Profile, External Tools, Bridge & Timers

1. Write `~/.config/reachy_brains/env` (mode `600`) on the Pi using `.env.example` with the user's real keys and host LAN IP.
2. Run the Pi installer:
   ```bash
   bash scripts/install_pi.sh --host reachy-mini.local --apply
   ```
   This installs:
   - All 4 patch groups (`en-reachy_r` PR 636, hold-gaze, memory hooks, timer sleep-lock) via `patches/apply_patches.py`
   - `wake-word/` into `/venvs/apps_venv` + `/etc/systemd/system/reachy-wake-app.service` + `~/.config/reachy_wake_app/config.json` (`wake_threshold: 0.8`)
   - `voice-and-personality/profile/desk_companion/profile.md` into `~/reachy_brains/external_profiles/desk_companion/`
   - All external tools (`voice-and-personality/tools/*`, `memory-architecture/robot/{_reachy_memory_client,recall_memory,remember_now,forget_memory}.py`, `eink-companion/robot/screen.py`, `tools/timer/*.py`) into `~/reachy_brains/external_tools/`
   - `voice-and-personality/bridge/` + `~/reachy_brains/venv` + `gemini-bridge.service`
   - `/etc/systemd/system/reachy-mini-daemon.service.d/brains.conf` (which also loads `~/.config/reachy_brains/env` via `EnvironmentFile=-`)
   - `REACHY_MINI_CUSTOM_PROFILE=desk_companion` in `~/.config/reachy_mini/conversation_app/.env`
3. **Optional local Gemini Live bridge routing:** If you want the conversation app to talk to the local Gemini bridge instead of Pollen's hosted Hugging Face realtime server, add `HF_REALTIME_CONNECTION_MODE=local` and `HF_REALTIME_WS_URL=ws://127.0.0.1:8765/v1/realtime` to `~/.config/reachy_mini/conversation_app/.env`.

---

## Phase 5 — Verification Gate

Run all checks:
```bash
bash verify/check_pi.sh reachy-mini.local
bash verify/check_e2e.sh reachy-mini.local <YOUR_HOST_LAN_IP>
```
**Expected:**
- `reachy-wake-app.service` is `active`
- All external tools import cleanly in `/venvs/apps_venv/bin/python`
- All 4 patch groups verify present in the installed conversation app
- Pi reaches host memory (`:8771/health`) and host e-ink (`:8770/health`)

---

## Phase 6 — Live Voice Smoke Test (Human + Agent)
Ask the user to test out loud:
1. Say **"Hey Reachy"** → Reachy wakes in Robotic voice (`en-reachy_r`) with a fresh greeting informed by `wake-brief.md`.
2. Say **"Set a 15-second timer and put it on your screen"** → Timer shows on e-ink, auto-sleep stays locked, and Reachy speaks out loud when 15 seconds expire.
3. Say **"Remember that my favorite resistor kit is in drawer two"** → `remember_now` confirms.
4. Say **"Go to sleep"** → Reachy sleeps and flushes the session to the host.

---

## Rollback & Troubleshooting
- Every patched file in `reachy_mini_conversation_app` has a `.orig` backup beside it; restore any file by moving `*.orig` back.
- Wake-word false positives? Increase `wake_threshold` in `~/.config/reachy_wake_app/config.json` (default `0.8`, try `0.85`) and `sudo systemctl restart reachy-wake-app`.
- E-ink upload drops bytes? Keep the 512-byte chunk / 8 ms pacing in `eink_host.py`; do not burst 48 KB raw frames over USB CDC.

# Human Installation Guide

If you prefer to install manually (or review what an agent will do via `AGENTS.md`), follow these steps.

## 1. Prerequisites
- **Reachy Mini Wireless** running daemon `v1.16.0` and `reachy_mini_conversation_app v1.3.1`.
- **Host machine** (macOS or Linux) on the same LAN, with Python 3.11+, `ollama` (`ollama pull nomic-embed-text`), and `arduino-cli` (if flashing the e-ink board).
- **API Keys:** A Google Gemini API key (and optionally an OpenRouter API key for `think_hard`).

## 2. Configure & Render Templates
```bash
cp config.example.yaml config.yaml
# Edit config.yaml with your home directory, vault directory, and LAN IP
python3 scripts/render_templates.py --config config.yaml
```

## 3. Install Host Services (Memory + E-Ink)
```bash
# Optional: create a starter vault if you don't already have one
mkdir -p ~/reachy-vault
cp -rn memory-architecture/sample-vault/Reachy ~/reachy-vault/

# Install both host services (macOS launchd)
bash scripts/install_mac.sh
```
If you use Linux on the host, run `memory_service.py` and `display_service.py` under systemd user services instead of launchd.

## 4. Flash the E-Ink Board (Optional)
1. Download the SEENGREAT ESP32-C6 demo archive from https://seengreat.com/wiki/198/esp32c6-e-paper-driver-board.
2. Run `bash eink-companion/firmware/fetch_vendor_drivers.sh /path/to/ESP32-C6-Demo-Codes.zip`.
3. Compile and upload with `arduino-cli` using FQBN `esp32:esp32:esp32c6:CDCOnBoot=cdc`.

## 5. Deploy to Reachy Mini Wireless
1. Make sure Reachy is asleep (`curl -s http://reachy-mini.local:8000/api/apps/current-app-status` returns `null`).
2. Create `~/.config/reachy_brains/env` (mode `600`) on the Pi based on `.env.example`.
3. Run:
   ```bash
   bash scripts/install_pi.sh --host reachy-mini.local --dry-run
   bash scripts/install_pi.sh --host reachy-mini.local --apply
   ```

## 6. Verify
See [VERIFY.md](VERIFY.md).

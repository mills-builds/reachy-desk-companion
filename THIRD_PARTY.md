# Third-Party Software, Models, and Hardware Attribution

This project builds on several open-source projects and hardware platforms. Every modified file notes what changed from upstream.

## 1. Pollen Robotics — Reachy Mini SDK & Conversation App
- **Repositories:**
  - https://github.com/pollen-robotics/reachy_mini (tested on v1.16.0)
  - https://github.com/pollen-robotics/reachy_mini_conversation_app (tested on v1.3.1)
- **License:** Apache License 2.0
- **Hosted Robotic Voice (`en-reachy_r`, PR 636):**
  - Author: Andrés Marafioti (commit `78895a33181e5b190b88d5d2cacde3654edc8a42`, Dec 2026)
  - Files in `patches/01-voice-en-reachy-r-pr636/`: `voice_catalog.py` (with Apache-2.0 attribution header) and diffs for `config.py`, `huggingface_realtime.py`, `personality_routes.py`, and `tools/create_accessory_personality.py`. The PR 636 `console.py` hunks are combined cleanly with our memory & timer hooks in `patches/03-memory-hooks/console.py.combined.patch`.
- **Our patches on top of v1.3.1:**
  - `patches/02-hold-gaze/moves.py.patch`: keeps the head/body pose after moves instead of gliding back to center.
  - `patches/03-memory-hooks/`: injects Tier 1 wake brief in `prompts.py` and session transcript + PR 636 + timer-handler hooks in `console.py.combined.patch`.
  - `patches/04-timer-sleep-lock/`: suppresses inactivity auto-sleep and `go_to_sleep` while a countdown timer is active.

## 2. openWakeWord & Wake/Sleep Models
- **Repository:** https://github.com/dscripka/openWakeWord (v0.6.0)
- **Author:** David Scripka and contributors
- **Code License:** Apache License 2.0 (license text included at `wake-word/src/reachy_wake_app/vendor/openwakeword/LICENSE`).
- **Modifications:** VAD and custom-verifier imports removed from `__init__.py`; `tqdm` and `requests` made optional for lightweight Pi deployment.
- **Models & Training Data Licensing:**
  - The vendored `melspectrogram.onnx` and `embedding_model.onnx` feature extractors come from openWakeWord / Google's speech embedding model (Apache-2.0 code; see openWakeWord's README for upstream model notices).
  - The custom wake/sleep classifiers (`hey_reachy.onnx` and `sleep_reachy_v2.onnx`) were trained using openWakeWord's standard synthetic TTS (Piper) + open background/negative feature pipeline — **no personal or family voice recordings were used**. Because openWakeWord's standard training/validation negative feature datasets include non-commercial components (openWakeWord's pretrained models are distributed under **CC BY-NC-SA 4.0**), treat the bundled `.onnx` model weights as **non-commercial (CC BY-NC-SA 4.0)** unless you retrain them on strictly commercially licensed audio datasets.

## 3. Offline Wake-Word Inspiration
- **Author:** Chiwai Chan, *"Reachy Mini x Strands Agent on Jetson Thor - Part 3: Offline 'Hey Reachy' Wake-Up with Vosk (No LLM)"* (June 2026), https://www.chiwaichan.co.nz/blog/2026/06/24/reachy-mini-offline-voice-wake-up-vosk/

## 4. E-Ink Hardware & Vendor Drivers (Not Bundled)
- **Display:** Waveshare 7.5" e-Paper V2 (800×480 B/W).
- **Driver Board:** SEENGREAT ESP32-C6 E-Paper Driver Board (wiki: https://seengreat.com/wiki/198/esp32c6-e-paper-driver-board).
- **Why drivers are fetched separately:** SEENGREAT's Arduino demo archive (`epd_7inch5_bw.*`, `epd_gui.*`, and bitmap `font*.cpp` carrying STMicroelectronics copyright headers) has no explicit open-source license file. We do **not** redistribute those vendor files; run `eink-companion/firmware/fetch_vendor_drivers.sh` with the downloaded vendor archive during installation.

## 5. E-Ink Host Fonts
- `eink-companion/host/screens.py` and `eink_host.py` search for open-licensed TrueType fonts (**Inter** under SIL OFL 1.1, **DejaVu Sans** under the Bitstream Vera license with public-domain modifications, or **Liberation Sans 2.x** under SIL OFL 1.1) via `REACHY_EINK_FONT_DIR` or standard font directories, with Pillow's built-in default font as fallback. No proprietary OS system fonts are required or redistributed.

## 6. 3D-Printed Stand & Enclosure
- Parametric CadQuery CAD scripts and exported STL files in `eink-companion/stand-3d-print/` are original designs released under the Apache License 2.0 (same as this repository).

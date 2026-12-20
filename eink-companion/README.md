# 7.5" E-Ink Companion Display

USB-serial companion display for Reachy Mini Wireless using a **Waveshare 7.5" 800×480 B/W e-Paper V2** panel and a **SEENGREAT ESP32-C6 E-Paper Driver Board** (DIP switches S1 & S2 ON).

## Components
- **`firmware/epd_companion/epd_companion.ino`:** USB CDC serial command listener (`PING`, `INFO`, `BEGIN`, `TEXT`, `LINE`, `RECT`, `CIRCLE`, `SHOW`, `CLEAR`, `FRAME <crc32hex>`). Refreshes only on demand and puts the panel into deep sleep after every refresh.
- **`firmware/fetch_vendor_drivers.sh`:** Extracts the required SEENGREAT vendor driver/font files from the vendor demo archive (not redistributed here).
- **`host/`:**
  - `display_service.py`: Local HTTP service on port `8770` (`POST /screen`, `GET /health`) with 3x USB retry + backoff and idle-clock management.
  - `eink_host.py`: Paced 512-byte chunk / 8 ms serial uploader with CRC32 verification.
  - `screens.py`: Pillow 800×480 1-bit layouts using open-licensed fonts (Inter / DejaVu Sans / Liberation Sans).
  - `screen_voice.py`: Voice phrase & structured tool-call dispatcher (lists, hand-drawn Gemini sketches, notes, timers/reminders, day-at-a-glance, flashcards, picture stories, live camera portraits, idle clock).
  - `drawing_gen.py`: Hand-drawn ink-sketch generator via Gemini image model.
- **`robot/screen.py`:** Reachy external tool reading `REACHY_EINK_URL` from the environment.
- **`stand-3d-print/`:** Ready-to-print v5 3-angle stand + enclosure STLs and parametric CadQuery sources.

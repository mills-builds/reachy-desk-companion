# Reachy Desk Companion

A complete, modular, **agent-facing** stack for turning a **Pollen Robotics Reachy Mini Wireless** into a voice-first desk companion with:

1. **Offline Wake Word (`wake-word/`)** — Always-on local *"Hey Reachy"* wake and *"go to sleep"* listener on the Pi using `openWakeWord` + ONNX Runtime (threshold `0.8`), with cross-wake guard and timer sleep-lock.
2. **Voice, Personality & Motion (`voice-and-personality/`)** — Pollen's Robotic voice (`en-reachy_r`, PR 636), a clean customizable `desk_companion` personality template, hold-gaze motion patch, precision `look` / `look_at` / `scan` / `gesture` / `stop_moving` tools, `think_hard` escalated reasoning, and an optional local Gemini Live WebSocket bridge.
3. **3-Tier Local Memory Architecture (`memory-architecture/`)** — Replaces stock 60-fact flat memory with a 100% local memory service (LAN or on-robot `127.0.0.1:8771` loopback) backed by any Markdown/Obsidian vault:
   - **Tier 1 (Wake Brief):** ~1.5 KB context injected automatically at wake (~8 ms LAN / < 1 ms loopback).
   - **Tier 2 (Live Recall + Graph Retrieval):** SQLite FTS5 (BM25) + 1–2 hop `[[wikilink]]` & backlink graph traversal + optional Ollama `nomic-embed-text` vector search via RRF, with strict tombstone enforcement.
   - **Tier 3 (Nightly Vault Flush & Multi-Robot Scoped Sync):** Secret-scanned episodic distillation plus Single-Writer Gatekeeper selective replication (`sync_scope.py` + per-robot manifests in `memory-architecture/manifests/`).
4. **7.5" E-Ink Companion Display + 3D-Printed Stand (`eink-companion/`)** — USB-serial ESP32-C6 firmware for a Waveshare 7.5" 800×480 B/W panel, Mac/Linux rendering service (lists, hand-drawn Gemini sketches, timers/reminders, notes, flashcards, picture stories, live camera portraits, idle clock), voice `screen` tool, and ready-to-print v5 3-angle stand + enclosure STLs and CadQuery sources.
5. **Countdown Timer + Sleep-Lock (`tools/timer/`)** — Native voice countdown timer that syncs with the e-ink display, proactively speaks out loud when time expires, and blocks auto-sleep / sleep wake-word / `go_to_sleep` while any timer is active.

> **Pointing an AI agent at this repo?** Start with **[AGENTS.md](AGENTS.md)**. It is an ordered, deterministic runbook with exact commands, expected outputs, and verification checks after every phase.

---

## Architecture

```
┌──────────────────────────┐        LAN HTTP        ┌───────────────────────────────────┐
│   Reachy Mini Wireless   │ ◄────────────────────► │     Host Computer (Mac / Linux)   │
│  (Raspberry Pi / Linux)  │                        │                                   │
│                          │  :8771 /brief, /recall │  memory_service.py (SQLite FTS5 + │
│  reachy-wake-app.service │  /capture, /forget,    │  Ollama nomic-embed-text)         │
│                          │  /sessions             │                                   │
│   └─ openWakeWord ONNX   │                        │   └─ Markdown / Obsidian Vault    │
│                          │                        │   └─ flush_to_vault.py (nightly)  │
│  reachy-mini-daemon      │  :8770 /screen         │                                   │
│   └─ conversation_app    │                        │  display_service.py (Pillow)      │
│      ├─ en-reachy_r      │                        │   └─ USB-C serial (115200 baud)   │
│      ├─ desk_companion   │                        │       └─ ESP32-C6 + 7.5" E-Ink    │
│      ├─ external_tools/  │                        └───────────────────────────────────┘
│      └─ patches (1.3.1)  │
└──────────────────────────┘
```

## Hardware BOM

| Component | Notes |
|---|---|
| **Pollen Robotics Reachy Mini Wireless** | Tested on daemon `v1.16.0` + `reachy_mini_conversation_app v1.3.1` |
| **Host Computer (macOS or Linux)** | Runs local memory service (:8771), Ollama (`nomic-embed-text`), and e-ink host (:8770) |
| **Waveshare 7.5" e-Paper V2 (800×480 B/W)** | Connected via 24-pin FPC to the driver board |
| **SEENGREAT ESP32-C6 E-Paper Driver Board** | USB-C data cable to host; DIP switches S1 & S2 ON |
| **3D-Printed Enclosure & v5 3-Angle Stand** | 4 STL parts in `eink-companion/stand-3d-print/stl/` (PLA/PETG, ~12°/20°/28° poses) |

## Quickstart

- **For an AI agent:** Read and execute **[AGENTS.md](AGENTS.md)** in order.
- **For a human:** Follow **[INSTALL.md](INSTALL.md)**, then run **[VERIFY.md](VERIFY.md)**.

## License & Attribution

All code and CAD/STL files are licensed under the **Apache License 2.0** (see [LICENSE](LICENSE), [NOTICE](NOTICE), and [THIRD_PARTY.md](THIRD_PARTY.md)). Note: bundled wake/sleep ONNX model weights in wake-word/src/reachy_wake_app/models/ should be treated as **CC BY-NC-SA 4.0 (non-commercial)** per openWakeWord's upstream dataset licensing.

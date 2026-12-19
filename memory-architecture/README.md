# 3-Tier Local Memory Architecture

Replaces Reachy's stock 60-fact flat memory with a 100% local LAN memory service backed by any Markdown or Obsidian vault.

## Tiers
1. **Tier 1 — Wake Brief (`wake-brief.md`):** Loaded into Reachy's system prompt at wake (~8 ms over LAN, cached locally on the Pi for offline resilience).
2. **Tier 2 — Live Recall (`indexer.py` + `memory_service.py`):** HTTP service on port `8771`. Hybrid SQLite FTS5 (BM25) + local Ollama `nomic-embed-text` cosine similarity via Reciprocal Rank Fusion (~85 ms median, hard 400 ms embedding timeout with clean FTS5 fallback). Strictly read-only on your vault via `O_NOFOLLOW` allowlist checks.
3. **Tier 3 — Nightly Vault Flush (`flush_to_vault.py`):** Filters trivial sessions, scans and redacts secret patterns, writes episodic notes to `<vault>/Reachy/episodic/YYYY-MM-DD-reachy-sessions.md`, and appends `remember_now` captures to `<vault>/Reachy/facts.md`.

## Dashboard
Open `dashboard.html` in a browser to inspect the 3-tier architecture and live service metrics.

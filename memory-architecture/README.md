# 3-Tier Local Memory Architecture

Replaces Reachy's stock 60-fact flat memory with a 100% local memory service (LAN or on-robot loopback `127.0.0.1:8771`) backed by any Markdown or Obsidian vault.

## Tiers
1. **Tier 1 — Wake Brief (`wake-brief.md`):** Loaded into Reachy's system prompt at wake (~8 ms over LAN or < 1 ms on-robot loopback, cached locally for offline resilience).
2. **Tier 2 — Live Recall (`indexer.py` + `memory_service.py`):** HTTP service on port `8771`. Hybrid SQLite FTS5 (BM25) + 1–2 hop `[[wikilink]]` & backlink graph traversal + optional local Ollama `nomic-embed-text` cosine similarity via Reciprocal Rank Fusion (hard 400 ms embedding cutoff with clean FTS5+graph fallback). Strictly read-only on your vault via `O_NOFOLLOW` allowlist checks, with `retracted_ids.json` tombstones enforced across both seed hits and graph-expanded neighbors.
3. **Tier 3 — Nightly Vault Flush (`flush_to_vault.py`):** Filters trivial sessions, scans and redacts secret patterns, writes episodic notes to `<vault>/Reachy/episodic/YYYY-MM-DD-reachy-sessions.md`, and appends `remember_now` captures to `<vault>/Reachy/facts.md`.

## Graph-Aware Retrieval (1–2 Hop `[[wikilink]]` & Backlinks)
- `indexer.py` extracts `[[wikilink]]` targets into a normalized `links` table in SQLite WAL (ignoring fenced code blocks, strikethrough, HTML comments, and binary asset embeds) and resolves targets strictly within the allowlisted `files` table.
- `POST /recall` accepts an optional `"graph_hops"` (`0`, `1`, or `2`; default `REACHY_MEMORY_GRAPH_HOPS=2`) to traverse forward links and bidirectional backlinks with hop-decay scoring, cycle prevention, and tombstone suppression.
- Run the reproducible flat vs. graph benchmark:
  ```bash
  python3 memory-architecture/bench_graph_retrieval.py --iters 30
  ```

## Multi-Robot Selective Replication (Single-Writer Gatekeeper)
- **Single-Writer Gatekeeper model:** One Gatekeeper/librarian owns all canonical writes to the master vault. Robots are strictly `read_only_consumer` replicas of their scoped slice and submit append-only captures/intake back.
- Declarative per-robot allowlist manifests live in `memory-architecture/manifests/` (stdlib JSON or TOML):
  - `reachy-office.json` — Office desk companion (`Reachy`, `Wiki`)
  - `microduck-workshop.json` — Workshop robot (`Microduck`, `Workshop`, `Wiki/Hardware`)
  - `family-living-room.json` — Shared living-room companion (`Family`, `Shared`, tag-scoped)
- `sync_scope.py` builds deterministic, revision-aware replicas that copy only permitted notes, redact out-of-scope `[[wikilinks]]` to `[redacted-link]` (zero cross-scope title or content leakage), redact secret patterns, build a scoped SQLite index, and monotonically propagate `retracted_ids.json` tombstones:
  ```bash
  python3 memory-architecture/sync_scope.py \
    --master-vault ~/reachy-vault \
    --manifest memory-architecture/manifests/microduck-workshop.json \
    --output /tmp/microduck-replica \
    --master-state ~/.reachy-memory \
    --verify
  ```

## On-Robot Hosting (`127.0.0.1:8771` Loopback)
- Set `REACHY_MEMORY_BIND=127.0.0.1` (use `systemd/reachy-memory-on-robot.service.template` on the Pi; `systemd/reachy-memory.service.template` preserves LAN+loopback `auto` binding for Linux host setups) to bind strictly on loopback with no LAN exposure, offline-safe `After=local-fs.target`, graceful `SIGTERM` WAL checkpointing, automatic corrupt-DB quarantine/rebuild, and atomic crash-safe `TranscriptSink` session recovery.
- Run the stdlib-only on-device resource and concurrent loopback benchmark (measures Linux RSS/PSS, SQLite WAL footprint, and concurrent query p50/p95 latency):
  ```bash
  python3 memory-architecture/bench_on_device.py --notes 80 --workers 4 --requests 160
  ```

## Dashboard
Open `dashboard.html` in a browser to inspect the 3-tier architecture and live service metrics.

## Configuration
| Variable | Default | Purpose |
| --- | --- | --- |
| `REACHY_MEMORY_VAULT` | `~/reachy-vault` | Root of your Markdown/Obsidian vault. |
| `REACHY_MEMORY_FOLDERS` | `Reachy,Wiki` | Comma-separated vault subfolders to index (relative to `REACHY_MEMORY_VAULT`), e.g. `Reachy,Wiki,Notes,Projects`. Only these folders are indexed; everything else in the vault is never read. Blank entries are ignored, absolute paths and `..` are rejected. |
| `REACHY_MEMORY_STATE` | `~/.reachy-memory` | Derived state (index, pending captures, sessions, tombstones, flush state). |
| `REACHY_MEMORY_BIND` | `auto` | Bind host policy: `127.0.0.1` / `loopback` for on-robot hosting, `auto` for LAN + loopback, or comma-separated private IPs. |
| `REACHY_MEMORY_PORT` | `8771` | HTTP listen port. |
| `REACHY_MEMORY_GRAPH_HOPS` | `2` | Default `[[wikilink]]` graph traversal depth (`0`, `1`, or `2`). |
| `REACHY_MEMORY_HOP_DECAY` | `0.60` | Per-hop score decay factor (`0.05`–`0.95`). |
| `REACHY_MEMORY_GRAPH_WEIGHT` | `0.45` | Graph RRF fusion weight relative to direct FTS5/vector RRF. |

#!/usr/bin/env bash
# Verify host memory (:8771), Ollama embeddings, and/or e-ink service (:8770).
set -euo pipefail

MODE="all"
[ "${1:-}" = "--memory" ] && MODE="memory"
[ "${1:-}" = "--eink" ] && MODE="eink"

if [ "$MODE" = "all" ] || [ "$MODE" = "memory" ]; then
  echo "==> Checking Memory Service (:8771)"
  body="$(curl -fsS -m 5 http://127.0.0.1:8771/health)"; printf '%s\n' "${body:0:300}"
  body="$(curl -fsS -m 5 http://127.0.0.1:8771/brief)"; printf '%s\n' "${body:0:300}"
  echo "==> Checking /recall latency"
  body="$(curl -fsS -m 5 -w "\nrecall_time_s=%{time_total}" -X POST http://127.0.0.1:8771/recall \
    -H 'Content-Type: application/json' -d '{"query":"desk","limit":3}')"; printf '%s\n' "${body:0:400}"
  if command -v ollama >/dev/null 2>&1; then
    ollama list | grep -q 'nomic-embed-text' && echo "OK: Ollama nomic-embed-text installed." || echo "WARN: nomic-embed-text not pulled yet (FTS5-only fallback active)."
  fi
  echo "OK: Memory service healthy."
fi

if [ "$MODE" = "all" ] || [ "$MODE" = "eink" ]; then
  echo "==> Checking E-Ink Display Service (:8770)"
  body="$(curl -fsS -m 5 http://127.0.0.1:8770/health)"; printf '%s\n' "${body:0:300}"
  echo "OK: E-Ink service healthy."
fi

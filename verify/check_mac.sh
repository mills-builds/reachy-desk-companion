#!/usr/bin/env bash
# Verify host memory (:8771), Ollama embeddings, and/or e-ink service (:8770).
set -euo pipefail

MODE="all"
[ "${1:-}" = "--memory" ] && MODE="memory"
[ "${1:-}" = "--eink" ] && MODE="eink"

if [ "$MODE" = "all" ] || [ "$MODE" = "memory" ]; then
  echo "==> Checking Memory Service (:8771)"
  curl -fsS -m 5 http://127.0.0.1:8771/health | head -c 300; echo
  curl -fsS -m 5 http://127.0.0.1:8771/brief | head -c 300; echo
  echo "==> Checking /recall latency"
  curl -fsS -m 5 -w "\nrecall_time_s=%{time_total}\n" -X POST http://127.0.0.1:8771/recall \
    -H 'Content-Type: application/json' -d '{"query":"desk","limit":3}' | head -c 400; echo
  if command -v ollama >/dev/null 2>&1; then
    ollama list | grep -q 'nomic-embed-text' && echo "OK: Ollama nomic-embed-text installed." || echo "WARN: nomic-embed-text not pulled yet (FTS5-only fallback active)."
  fi
  echo "OK: Memory service healthy."
fi

if [ "$MODE" = "all" ] || [ "$MODE" = "eink" ]; then
  echo "==> Checking E-Ink Display Service (:8770)"
  curl -fsS -m 5 http://127.0.0.1:8770/health | head -c 300; echo
  echo "OK: E-Ink service healthy."
fi

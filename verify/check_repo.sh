#!/usr/bin/env bash
# Offline sanity checks for the repository checkout.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
echo "==> Checking Python syntax (py_compile)"
python3 - <<'PY' "$REPO"
import pathlib, py_compile, sys
root = pathlib.Path(sys.argv[1])
py_files = sorted(root.rglob("*.py"))
assert py_files, "No Python files found"
for p in py_files:
    py_compile.compile(str(p), doraise=True)
print(f"OK: {len(py_files)} Python files compiled cleanly.")
PY

echo "==> Checking shell scripts (bash -n)"
sh_count=0
while IFS= read -r -d '' f; do
  bash -n "$f"
  sh_count=$((sh_count + 1))
done < <(find "$REPO" -name '*.sh' -print0)
echo "OK: $sh_count shell scripts passed bash -n."

echo "==> Checking JSON files"
python3 - <<'PY' "$REPO"
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
j_files = sorted(root.rglob("*.json"))
for p in j_files:
    json.loads(p.read_text(encoding="utf-8"))
print(f"OK: {len(j_files)} JSON files parsed cleanly.")
PY

echo "==> Running memory-architecture end-to-end tests (unittest, offline)"
(cd "$REPO" && PYTHONDONTWRITEBYTECODE=1 python3 -m unittest verify/test_memory_architecture.py)

echo "==> Running graph retrieval, scoped sync & on-robot hosting tests (unittest, offline)"
(cd "$REPO" && PYTHONDONTWRITEBYTECODE=1 python3 -m unittest verify/test_graph_and_sync.py)

echo "==> Running eink-companion & timer contract tests (unittest, offline)"
(cd "$REPO" && PYTHONDONTWRITEBYTECODE=1 python3 -m unittest verify/test_eink_companion.py)

echo "==> Checking required top-level files"
for req in README.md AGENTS.md INSTALL.md VERIFY.md LICENSE NOTICE THIRD_PARTY.md .env.example config.example.yaml; do
  [ -f "$REPO/$req" ] || { echo "MISSING: $req" >&2; exit 1; }
done
echo "ALL REPO CHECKS PASSED."

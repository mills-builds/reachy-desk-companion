#!/usr/bin/env bash
# Verify cross-LAN connectivity from Reachy Pi to Host memory (:8771) and e-ink (:8770).
set -euo pipefail

PI_HOST="${1:-reachy-mini.local}"
HOST_IP="${2:?Usage: $0 <pi-host> <host-lan-ip> [pi-user]}"
USER_NAME="${3:-pollen}"

ssh -o BatchMode=yes -o ConnectTimeout=8 "$USER_NAME@$PI_HOST" bash -s -- "$HOST_IP" <<'REMOTE'
set -euo pipefail
HOST_IP="$1"
echo "==> Pi -> Host Memory (:8771/health)"
curl -fsS -m 5 "http://$HOST_IP:8771/health"; echo
echo "==> Pi -> Host E-Ink (:8770/health)"
curl -fsS -m 5 "http://$HOST_IP:8770/health"; echo
echo "ALL E2E CONNECTIVITY CHECKS PASSED."
REMOTE

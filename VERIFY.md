# Verification Checklist

Run these scripts to confirm every layer of the stack is healthy:

| Script | Scope | What it verifies |
|---|---|---|
| `bash verify/check_repo.sh` | Local checkout | Python syntax (`py_compile`), shell syntax (`bash -n`), JSON/plist validity, required files present |
| `bash verify/check_mac.sh` | Host computer | Memory service (`:8771/health`, `/brief`, `/recall`), Ollama `nomic-embed-text`, E-Ink service (`:8770/health`) |
| `bash verify/check_pi.sh reachy-mini.local` | Reachy Pi | `reachy-wake-app.service`, daemon drop-in, external tools import, patches applied, profile valid |
| `bash verify/check_e2e.sh reachy-mini.local <HOST_LAN_IP>` | Cross-LAN | Pi → Host memory round-trip, Pi → Host e-ink health check |

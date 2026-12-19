#!/usr/bin/env python3
"""Render *.template files (launchd plists, morning_list.sh) from config.yaml."""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def parse_simple_yaml(path: Path) -> dict[str, str]:
    """Minimal key extractor for flat/one-level config.yaml (no PyYAML dependency required)."""
    out: dict[str, str] = {}
    section = ""
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if not line.startswith(" ") and line.endswith(":"):
            section = line[:-1].strip()
            continue
        m = re.match(r"^\s+([A-Za-z0-9_]+):\s*(.+)$", line)
        if m:
            val = m.group(2).strip().strip('"').strip("'")
            out[f"{section}.{m.group(1)}"] = val
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Render repo templates from config.yaml")
    ap.add_argument("--config", default=str(REPO / "config.yaml"))
    args = ap.parse_args()

    cfg_path = Path(args.config)
    if not cfg_path.is_file():
        print(f"Config not found: {cfg_path}. Copy config.example.yaml to config.yaml first.", file=sys.stderr)
        return 1

    cfg = parse_simple_yaml(cfg_path)
    subs = {
        "__HOME__": cfg.get("host.home_dir", str(Path.home())),
        "__REPO_DIR__": cfg.get("host.repo_dir", str(REPO)),
        "__VAULT_DIR__": cfg.get("host.vault_dir", str(Path.home() / "reachy-vault")),
        "YOUR_HOST_LAN_IP": cfg.get("host.lan_ip", "127.0.0.1"),
    }

    templates = sorted(REPO.rglob("*.template"))
    for tpl in templates:
        dst = tpl.with_suffix("")
        txt = tpl.read_text(encoding="utf-8")
        for k, v in subs.items():
            txt = txt.replace(k, v)
        dst.write_text(txt, encoding="utf-8")
        if dst.suffix == ".sh":
            os.chmod(dst, 0o755)
        print(f"Rendered {dst.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

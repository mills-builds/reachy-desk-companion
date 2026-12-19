#!/usr/bin/env python3
"""Apply Reachy Desk Companion patches cleanly to reachy_mini_conversation_app 1.3.1.

Usage:
  python3 patches/apply_patches.py --target /venvs/apps_venv/lib/python3.12/site-packages/reachy_mini_conversation_app --dry-run
  python3 patches/apply_patches.py --target /venvs/apps_venv/lib/python3.12/site-packages/reachy_mini_conversation_app

Features:
  - Backs up every modified file once (*.orig) before patching.
  - Idempotent: detects already-applied patches and skips them cleanly.
  - Supports --only (pr636, hold-gaze, memory, timer) to apply a subset.
"""
from __future__ import annotations

import argparse
import filecmp
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

GROUPS = {
    "pr636": [
        ("copy", HERE / "01-voice-en-reachy-r-pr636" / "voice_catalog.py", "voice_catalog.py"),
        ("patch", HERE / "01-voice-en-reachy-r-pr636" / "config.py.patch", "config.py"),
        ("patch", HERE / "01-voice-en-reachy-r-pr636" / "huggingface_realtime.py.patch", "huggingface_realtime.py"),
        ("patch", HERE / "01-voice-en-reachy-r-pr636" / "personality_routes.py.patch", "personality_routes.py"),
        ("patch", HERE / "01-voice-en-reachy-r-pr636" / "tools_create_accessory_personality.py.patch", "tools/create_accessory_personality.py"),
    ],
    "hold-gaze": [
        ("patch", HERE / "02-hold-gaze" / "moves.py.patch", "moves.py"),
    ],
    "memory": [
        ("patch", HERE / "03-memory-hooks" / "prompts.py.patch", "prompts.py"),
        ("patch", HERE / "03-memory-hooks" / "console.py.combined.patch", "console.py"),
    ],
    "timer": [
        ("patch", HERE / "04-timer-sleep-lock" / "main.py.patch", "main.py"),
        ("patch", HERE / "04-timer-sleep-lock" / "tools_core_tools.py.patch", "tools/core_tools.py"),
        ("patch", HERE / "04-timer-sleep-lock" / "tools_go_to_sleep.py.patch", "tools/go_to_sleep.py"),
    ],
}


def run_patch(target_dir: Path, patch_file: Path, dry_run: bool) -> str:
    rev = subprocess.run(
        ["patch", "-p1", "--dry-run", "-R", "-N", "-i", str(patch_file)],
        cwd=str(target_dir),
        capture_output=True,
        text=True,
    )
    if rev.returncode == 0:
        return "already-applied"

    cmd = ["patch", "-p1", "-N", "-i", str(patch_file)]
    if dry_run:
        cmd.insert(2, "--dry-run")
    res = subprocess.run(cmd, cwd=str(target_dir), capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Failed applying {patch_file.name}:\n{res.stdout}\n{res.stderr}")
    return "dry-run-ok" if dry_run else "applied"


def main() -> int:
    ap = argparse.ArgumentParser(description="Apply Reachy Desk Companion patches to reachy_mini_conversation_app 1.3.1")
    ap.add_argument("--target", required=True, help="Path to installed reachy_mini_conversation_app package directory")
    ap.add_argument("--dry-run", action="store_true", help="Check patches without modifying files")
    ap.add_argument("--only", nargs="*", choices=list(GROUPS.keys()), default=list(GROUPS.keys()))
    args = ap.parse_args()

    target = Path(args.target).resolve()
    if not (target / "console.py").is_file():
        print(f"ERROR: {target} does not look like a reachy_mini_conversation_app package directory.", file=sys.stderr)
        return 2

    for group in args.only:
        print(f"==> [{group}]")
        for kind, src, rel in GROUPS[group]:
            dst = target / rel
            if kind == "copy":
                if dst.exists() and filecmp.cmp(src, dst, shallow=False):
                    print(f"  [already-applied] {rel} ({src.name})")
                elif args.dry_run:
                    print(f"  [dry-run-ok] copy {src.name} -> {rel}")
                else:
                    if dst.exists() and not dst.with_suffix(dst.suffix + ".orig").exists():
                        shutil.copy2(dst, dst.with_suffix(dst.suffix + ".orig"))
                    shutil.copy2(src, dst)
                    print(f"  [applied] {rel}")
            else:
                if not args.dry_run and dst.exists() and not dst.with_suffix(dst.suffix + ".orig").exists():
                    shutil.copy2(dst, dst.with_suffix(dst.suffix + ".orig"))
                status = run_patch(target, src, args.dry_run)
                print(f"  [{status}] {rel} ({src.name})")
    print("All requested patches processed cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

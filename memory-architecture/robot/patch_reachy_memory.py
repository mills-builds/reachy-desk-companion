#!/usr/bin/env python3
"""patch_reachy_memory.py - idempotent patches for Reachy's conversation app (PR 636 dev build).

  prompts.py : get_session_instructions() prepends the Tier 1 wake brief from the Mac memory
               service (GET /brief, 200 ms timeout), falling back to the cached copy on Reachy.
  console.py : final transcript turns are appended to sessions/<id>.jsonl; LocalStream.close()
               marks the session done and uploads finished sessions + pending_sync/ to the Mac;
               startup retries anything left from the previous run.

Usage:
  patch_reachy_memory.py <conversation_app_package_dir> [--check]
Each patch checks for its anchor text and refuses if the file does not match, so an
unexpected app version is never half-patched.
"""
from __future__ import annotations

import sys
from pathlib import Path

MARK = "reachy-memory hook"

PROMPTS_ANCHOR = "    memory_prompt = format_memory_for_prompt(instance_path)\n"
PROMPTS_IMPORT_ANCHOR = "from reachy_mini_conversation_app.memory import format_memory_for_prompt\n"
PROMPTS_IMPORT = '''

import sys


def _reachy_memory_brief() -> str:
    """reachy-memory hook: Tier 1 wake brief (live from the Mac, else the cached copy)."""
    import importlib.util as _ilu
    import os as _os
    from pathlib import Path as _P
    try:
        tools_dir = _os.environ.get("REACHY_MINI_EXTERNAL_TOOLS_DIRECTORY")
        candidates = ([_P(tools_dir)] if tools_dir else []) + [
            _P.home() / "reachy_brains" / "external_tools",
        ]
        for d in candidates:
            f = d / "_reachy_memory_client.py"
            if f.is_file():
                mod = sys.modules.get("reachy_memory_client")
                if mod is None:
                    spec = _ilu.spec_from_file_location("reachy_memory_client", f)
                    mod = _ilu.module_from_spec(spec)
                    sys.modules["reachy_memory_client"] = mod
                    spec.loader.exec_module(mod)
                brief, _src = mod.fetch_brief()
                return brief
    except Exception:  # never break the conversation over memory
        logger.warning("reachy-memory: wake brief unavailable", exc_info=True)
    return ""
'''
PROMPTS_NEW = '''    _brief = _reachy_memory_brief()  # reachy-memory hook
    if _brief:
        instructions = f"{_brief}\\n\\n{instructions}"

    memory_prompt = format_memory_for_prompt(instance_path)
'''

CONSOLE_DISPATCH_ANCHOR = '''        if final:
            self._publish_conversation_event("conversation.transcript", params)
'''
CONSOLE_DISPATCH_NEW = '''        if final:
            self._publish_conversation_event("conversation.transcript", params)
            _reachy_memory_record(role, text)  # reachy-memory hook
'''
CONSOLE_CLOSE_ANCHOR = '''        logger.info("Stopping LocalStream...")
'''
CONSOLE_CLOSE_NEW = '''        logger.info("Stopping LocalStream...")
        _reachy_memory_finish()  # reachy-memory hook
'''
CONSOLE_INIT_ANCHOR = '''        self._startup_accessory_personality = startup_accessory_personality
        self._install_handler(handler)
'''
CONSOLE_INIT_NEW = '''        self._startup_accessory_personality = startup_accessory_personality
        self._install_handler(handler)
        _reachy_memory_startup()  # reachy-memory hook
'''
CONSOLE_HELPERS = '''

# --- reachy-memory hook helpers (added by patch_reachy_memory.py) ---
def _reachy_memory_client():
    import sys
    import importlib.util as _ilu
    import os as _os
    from pathlib import Path as _P
    mod = sys.modules.get("reachy_memory_client")
    if mod is not None:
        return mod
    tools_dir = _os.environ.get("REACHY_MINI_EXTERNAL_TOOLS_DIRECTORY")
    candidates = ([_P(tools_dir)] if tools_dir else []) + [
        _P.home() / "reachy_brains" / "external_tools",
    ]
    for d in candidates:
        f = d / "_reachy_memory_client.py"
        if f.is_file():
            spec = _ilu.spec_from_file_location("reachy_memory_client", f)
            mod = _ilu.module_from_spec(spec)
            sys.modules["reachy_memory_client"] = mod
            spec.loader.exec_module(mod)
            return mod
    return None


def _reachy_memory_record(role, text) -> None:
    try:
        mod = _reachy_memory_client()
        if mod is not None:
            mod.sink().record(role, text)
    except Exception:
        logger.debug("reachy-memory: transcript record failed", exc_info=True)


def _reachy_memory_finish() -> None:
    try:
        mod = _reachy_memory_client()
        if mod is not None and mod._sink is not None:
            mod.sink().finish()
    except Exception:
        logger.debug("reachy-memory: session finish failed", exc_info=True)


def _reachy_memory_startup() -> None:
    try:
        mod = _reachy_memory_client()
        if mod is not None:
            mod.recover_unfinished_sessions()
            mod.sync_in_background()
    except Exception:
        logger.debug("reachy-memory: startup sync failed", exc_info=True)
'''


def patch_file(path: Path, edits, check: bool) -> str:
    src = path.read_text(encoding="utf-8")
    if MARK in src:
        return "already patched"
    for anchor, _new in edits:
        n = src.count(anchor)
        if n != 1:
            raise SystemExit(f"{path}: anchor found {n} times (expected 1): {anchor.strip()!r}; not patching")
    if check:
        return "would patch"
    for anchor, new in edits:
        src = src.replace(anchor, new, 1)
    path.write_text(src, encoding="utf-8")
    return "patched"


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    pkg = Path(sys.argv[1])
    check = "--check" in sys.argv
    prompts = pkg / "prompts.py"
    console = pkg / "console.py"
    for p in (prompts, console):
        if not p.is_file():
            raise SystemExit(f"missing {p}")
    print("prompts.py:", patch_file(prompts, [
        (PROMPTS_IMPORT_ANCHOR, PROMPTS_IMPORT_ANCHOR + PROMPTS_IMPORT),
        (PROMPTS_ANCHOR, PROMPTS_NEW),
    ], check))
    print("console.py:", patch_file(console, [
        (CONSOLE_DISPATCH_ANCHOR, CONSOLE_DISPATCH_NEW),
        (CONSOLE_CLOSE_ANCHOR, CONSOLE_CLOSE_NEW),
        (CONSOLE_INIT_ANCHOR, CONSOLE_INIT_NEW),
    ], check))
    if not check:
        src = console.read_text(encoding="utf-8")
        if "def _reachy_memory_client()" not in src:
            console.write_text(src.rstrip("\n") + "\n" + CONSOLE_HELPERS, encoding="utf-8")
    import py_compile
    if not check:
        py_compile.compile(str(prompts), doraise=True)
        py_compile.compile(str(console), doraise=True)
        print("compiled OK")


if __name__ == "__main__":
    main()

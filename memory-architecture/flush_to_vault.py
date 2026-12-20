#!/usr/bin/env python3
"""flush_to_vault.py - Tier 3 nightly handoff: distill Reachy sessions & captures into your Markdown/Obsidian vault.

Runs nightly (launchd com.reachy.memory-flush) or manually:
  python3 flush_to_vault.py --dry-run   # preview markdown note without writing
  python3 flush_to_vault.py             # write note to $REACHY_MEMORY_VAULT/Reachy/episodic/

Steps:
 1. Read ~/.reachy-memory/sessions/*.jsonl, pending_captures.jsonl, and retracted_ids.json.
 2. Skip trivial sessions (< 2 meaningful user turns or greeting/time-only chatter).
 3. Secret-scan the output for API keys, private keys, and credentials; redact any match.
 4. Write an episodic Markdown note into <vault>/Reachy/episodic/YYYY-MM-DD-reachy-sessions.md
    and append explicit remember_now captures to <vault>/Reachy/facts.md.
 5. Record exported IDs in ~/.reachy-memory/flush_state.json so nothing is exported twice.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import indexer as ix  # noqa: E402

STATE_PATH = ix.STATE_DIR / "flush_state.json"

SECRET_PATTERNS = [
    r"sk-[A-Za-z0-9]{20,}",
    r"xai-[A-Za-z0-9]{20,}",
    r"gh[pousr]_[A-Za-z0-9]{30,}",
    r"github_pat_[A-Za-z0-9_]{20,}",
    r"AKIA[0-9A-Z]{16}",
    r"AIza[0-9A-Za-z_-]{30,}",
    r"xox[abprs]-[A-Za-z0-9-]+",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----",
    r"(?i:(password|passwd|secret|api[_-]?key|token)\s*[:=]\s*\S{6,})",
    r"\b[0-9]{13,19}\b",
]
SECRET_RE = re.compile("|".join("(?:" + p + ")" for p in SECRET_PATTERNS))

TRIVIAL_USER = re.compile(
    r"^\W*(hey |hi |ok |okay )?reachy\W*$|^\W*(what time is it|what'?s the time|what is the time|what day is it|"
    r"hello|hi|hey|thanks|thank you|go to sleep|good night|goodnight|are you there|you there|never mind|nothing)\W*$",
    re.I,
)
TOOL_LINE = re.compile(r"Used tool |^\{.*\}$|^\[.*\]$", re.S)


def load_state() -> dict:
    try:
        d = json.loads(STATE_PATH.read_text())
        for k in ("sessions", "captures", "retractions", "notes"):
            d.setdefault(k, [])
        return d
    except (FileNotFoundError, json.JSONDecodeError):
        return {"sessions": [], "captures": [], "retractions": [], "notes": []}


def save_state(d: dict) -> None:
    ix.ensure_state_dirs()
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=2))
    os.replace(tmp, STATE_PATH)


def read_session(path: Path) -> dict:
    meta = {"session_id": path.stem}
    turns = []
    for rec in ix.read_jsonl(path):
        if rec.get("type") == "session":
            meta.update(rec)
        else:
            turns.append(rec)
    meta["turn_list"] = turns
    return meta


def meaningful_user_turns(turns: list[dict]) -> list[str]:
    out = []
    for t in turns:
        if t.get("role") != "user":
            continue
        txt = (t.get("text") or "").strip()
        if len(txt) < 3 or TRIVIAL_USER.match(txt):
            continue
        out.append(txt)
    return out


def is_trivial(sess: dict) -> bool:
    return len(meaningful_user_turns(sess["turn_list"])) < 2


def fmt_turn(t: dict) -> str:
    txt = (t.get("text") or "").strip().replace("\n", " ")
    if TOOL_LINE.search(txt):
        txt = txt[:300]
    ts = t.get("ts") or ""
    role = t.get("role") or "unknown"
    return f"- [{ts}] **{role}:** {txt}"


def redact_secrets(text: str) -> tuple[str, int]:
    hits = 0

    def _sub(_m):
        nonlocal hits
        hits += 1
        return "[REDACTED]"

    return SECRET_RE.sub(_sub, text), hits


@contextlib.contextmanager
def single_instance():
    """Only one flusher at a time (nightly launchd run vs. a manual run)."""
    ix.ensure_state_dirs()
    fd = os.open(str(ix.STATE_DIR / "flush.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit("Another flush_to_vault.py run is in progress; try again later.")
        yield
    finally:
        os.close(fd)


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def purge_retracted(reachy_root: Path, ret: dict) -> int:
    """Deferred purge: strike forgotten facts out of Reachy's own vault files.

    Only files under the Reachy memory folder are touched (facts.md and episodic/*.md), and only
    lines that name a retracted capture id or match a retraction query. Matching lines are struck
    through (~~...~~); the indexer drops struck-through text, so forgotten facts leave recall.
    Idempotent: already struck lines are skipped.
    """
    ids = [i for i in ret.get("ids", []) if isinstance(i, str) and i]
    matchers = ix.retracted_matchers(ret)
    if not ids and not matchers:
        return 0
    files = [reachy_root / "facts.md"]
    ep = reachy_root / "episodic"
    if ep.is_dir():
        files += sorted(ep.glob("*.md"))
    struck = 0
    for f in files:
        if f.is_symlink() or not f.is_file():
            continue
        text = _read_text(f)
        if not text:
            continue
        out = []
        changed = False
        in_retracted_section = False
        for line in text.splitlines(keepends=True):
            body = line.rstrip("\r\n")
            eol = line[len(body):]
            stripped = body.strip()
            if stripped.startswith("#"):
                in_retracted_section = stripped.lower().startswith("## retracted facts")
            if (not stripped or stripped.startswith("#") or stripped == "---" or in_retracted_section
                    or stripped.startswith("~~") or stripped.startswith("- ~~")):
                out.append(line)
                continue
            hit = any(re.search(r"(?<![\w])" + re.escape(i) + r"(?![\w])", body) for i in ids)
            if not hit and matchers and not stripped.startswith("- Retracted "):
                hit = ix.is_retracted_text(ix.norm(body), matchers)
            if hit:
                indent = body[: len(body) - len(body.lstrip())]
                out.append(f"{indent}~~{stripped}~~{eol}")
                struck += 1
                changed = True
            else:
                out.append(line)
        if changed:
            tmp = f.with_name(f.name + ".flush.tmp")
            tmp.write_text("".join(out), encoding="utf-8")
            os.replace(tmp, f)
    return struck


def main() -> int:
    with single_instance():
        return _main()


def _main() -> int:
    ap = argparse.ArgumentParser(description="Flush Reachy sessions & captures to your Markdown vault")
    ap.add_argument("--dry-run", action="store_true", help="Print generated note without writing")
    args = ap.parse_args()

    state = load_state()
    done_sess = set(state["sessions"])
    done_caps = set(state["captures"])
    done_rets = set(state["retractions"])

    sessions_dir = ix.STATE_DIR / "sessions"
    new_sessions = []
    if sessions_dir.is_dir():
        for p in sorted(sessions_dir.glob("*.jsonl")):
            sid = p.stem
            if sid in done_sess:
                continue
            sess = read_session(p)
            if not is_trivial(sess):
                new_sessions.append(sess)
            elif not args.dry_run:
                state["sessions"].append(sid)

    ret = ix.read_retracted()
    retracted_ids = set(ret.get("ids", []))
    new_caps = [c for c in ix.all_captures()
                if c.get("id") and c["id"] not in done_caps
                and c.get("status") != "retracted" and c["id"] not in retracted_ids]
    new_rets = [r for r in ret.get("retractions", []) if r.get("id") and r["id"] not in done_rets]

    reachy_root = ix.ALLOWLIST.get("reachy") or next(iter(ix.ALLOWLIST.values()))
    ep_dir = reachy_root / "episodic"
    existing = ""
    for prev in sorted(ep_dir.glob("*-reachy-sessions.md")) if ep_dir.is_dir() else []:
        existing += _read_text(prev)
    facts_path = reachy_root / "facts.md"
    existing_facts = _read_text(facts_path)
    # Crash safety: if a previous run wrote records but died before saving flush_state.json,
    # the record ids are already in the notes; do not append them a second time.
    new_sessions = [s for s in new_sessions if f"## Session {s['session_id']}\n" not in existing + "\n"]
    new_caps = [c for c in new_caps if not re.search(r"(?<![\w])" + re.escape(str(c["id"])) + r"(?![\w])", existing_facts)]
    new_rets = [r for r in new_rets if f"Retracted {r['id']}:" not in existing]

    if not new_sessions and not new_caps and not new_rets:
        print("Nothing new to flush.")
        if not args.dry_run:
            purged = purge_retracted(reachy_root, ret)
            if purged:
                print(f"Struck through {purged} forgotten line(s) in Reachy's vault files.")
            save_state(state)
        return 0

    today = dt.date.today().isoformat()
    header = ["---", f"date: {today}", "tags: [reachy, episodic]", "---", "", f"# Reachy Sessions — {today}", ""]
    lines = []

    if new_caps:
        lines.append("## Explicit Captures (remember_now)")
        for c in new_caps:
            lines.append(f"- {c['id']} ({c.get('ts', '')}): {c.get('fact', '')}")
        lines.append("")

    if new_rets:
        lines.append("## Retracted Facts (forget_memory)")
        for r in new_rets:
            ids = ", ".join(r.get("capture_ids") or []) or "no pending capture matched; match by text"
            query = json.dumps(r.get("query"), ensure_ascii=False)
            lines.append(f"- Retracted {r['id']}: query {query} | captures: {ids}")
        lines.append("")

    for s in new_sessions:
        lines.append(f"## Session {s['session_id']}")
        for t in s["turn_list"]:
            lines.append(fmt_turn(t))
        lines.append("")

    section, redacted_count = redact_secrets("\n".join(lines) + "\n")
    head, head_hits = redact_secrets("\n".join(header) + "\n")
    redacted_count += head_hits
    if redacted_count:
        print(f"Redacted {redacted_count} secret-like string(s) before writing.")

    if args.dry_run:
        print(head + section)
        return 0

    ep_dir = reachy_root / "episodic"
    ep_dir.mkdir(parents=True, exist_ok=True)
    out_file = ep_dir / f"{today}-reachy-sessions.md"
    # Only the first write of the day gets the YAML frontmatter + H1; later same-day runs append sections only.
    first_write = not out_file.exists() or out_file.stat().st_size == 0
    with out_file.open("a", encoding="utf-8") as fh:
        fh.write((head if first_write else "") + section)

    if new_caps:
        facts_file = reachy_root / "facts.md"
        facts_file.parent.mkdir(parents=True, exist_ok=True)
        prefix = ""
        if facts_file.exists() and facts_file.stat().st_size and not _read_text(facts_file).endswith("\n"):
            prefix = "\n"
        with facts_file.open("a", encoding="utf-8") as fh:
            fh.write(prefix)
            for c in new_caps:
                safe_txt, _ = redact_secrets(str(c.get("fact", "")))
                fh.write(f"- {c['id']} ({today}): {safe_txt}\n")

    # Mark flushed captures exported so the wake brief no longer lists them as "not yet filed".
    for c in new_caps:
        ix.append_jsonl(ix.PENDING_PATH, {"type": "status", "id": c["id"], "exported": True, "ts": ix.now_iso()})

    purged = purge_retracted(reachy_root, ix.read_retracted())
    if purged:
        print(f"Struck through {purged} forgotten line(s) in Reachy's vault files.")

    for s in new_sessions:
        state["sessions"].append(s["session_id"])
    for c in new_caps:
        state["captures"].append(c["id"])
    for r in new_rets:
        state["retractions"].append(r["id"])
    state["notes"].append(str(out_file))
    save_state(state)
    print(f"Flushed {len(new_sessions)} session(s), {len(new_caps)} capture(s), {len(new_rets)} retraction(s) -> {out_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""indexer.py - Reachy memory index (Tier 2) over a strict read-only vault allowlist.

Indexes markdown ONLY under the canonical roots listed in REACHY_MEMORY_FOLDERS
(comma-separated subfolders of $REACHY_MEMORY_VAULT; default "Reachy,Wiki"):
  ~/reachy-vault/Reachy
  ~/reachy-vault/Wiki
plus Reachy's own pending captures in ~/.reachy-memory/pending_captures.jsonl.

Every file is opened with O_NOFOLLOW on the final component and the opened descriptor is
verified (macOS F_GETPATH) to live under one of the allowlisted roots. Directory symlinks
are never followed. Symlinks, "..", and path traversal can therefore never escape.
The vault is only ever read; all derived state lives in ~/.reachy-memory/.

Search: SQLite FTS5 (porter stemming, BM25 weighted title > headings > tags > body) fused
with local Ollama nomic-embed-text cosine similarity via Reciprocal Rank Fusion. The query
embedding has a hard 400 ms cutoff (including queueing behind background embedding work);
on timeout or error the search falls back cleanly to FTS5-only.
"""
from __future__ import annotations

import array
import datetime as dt
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import stat
import threading
import time
import unicodedata
import urllib.request
from pathlib import Path

HOME = Path.home()
VAULT = Path(os.environ.get("REACHY_MEMORY_VAULT") or str(HOME / "reachy-vault")).expanduser()
DEFAULT_FOLDERS = "Reachy,Wiki"
# Root key used for Reachy's live pending captures in the chunk index. It is not a vault folder:
# captures are searchable in scope "all" and in scope "reachy" whatever REACHY_MEMORY_FOLDERS says.
CAPTURE_ROOT = "pending"
RESERVED_KEYS = {CAPTURE_ROOT, "captures"}


def _parse_folders(spec: str) -> dict[str, Path]:
    """Comma-separated vault subfolders -> {lowercase root key: path}. Blank entries are ignored."""
    out: dict[str, Path] = {}
    for raw in spec.split(","):
        name = raw.strip()
        if not name:
            continue
        if name.startswith(("/", "~")) or (len(name) > 1 and name[1] == ":"):
            continue  # absolute / home-relative paths are rejected
        name = name.strip("/")
        if not name:
            continue
        parts = [x for x in Path(name).parts if x not in ("", ".")]
        if Path(name).is_absolute() or ".." in parts or not parts:
            continue  # never let a configured folder escape the vault
        rel = "/".join(parts)
        key = rel.lower()
        if key in RESERVED_KEYS:
            continue  # would collide with the synthetic pending-capture root
        out.setdefault(key, VAULT / rel)
    return out


# Indexed vault subfolders, relative to REACHY_MEMORY_VAULT. Override with
# REACHY_MEMORY_FOLDERS="Reachy,Wiki,Notes,Projects". Root keys are the lowercased folder path.
ALLOWLIST = _parse_folders(os.environ.get("REACHY_MEMORY_FOLDERS", "") or DEFAULT_FOLDERS) \
    or _parse_folders(DEFAULT_FOLDERS)
STATE_DIR = Path(os.environ.get("REACHY_MEMORY_STATE") or str(HOME / ".reachy-memory")).expanduser()
DB_PATH = STATE_DIR / "index.sqlite"
PENDING_PATH = STATE_DIR / "pending_captures.jsonl"
RETRACTED_PATH = STATE_DIR / "retracted_ids.json"
SESSIONS_DIR = STATE_DIR / "sessions"

OLLAMA_URL = os.environ.get("REACHY_MEMORY_OLLAMA", "http://127.0.0.1:11434")
EMBED_MODEL = "nomic-embed-text"
EMBED_CUTOFF_S = float(os.environ.get("REACHY_MEMORY_EMBED_CUTOFF_S", "0.40"))
MAX_FILE_BYTES = 2_000_000
CHUNK_TARGET = 900
RRF_K = 60
INDEX_INTERVAL_S = 15
EMBED_BATCH = 16
GRAPH_HOPS_DEFAULT = max(0, min(2, int(os.environ.get("REACHY_MEMORY_GRAPH_HOPS", "2"))))
GRAPH_HOP_DECAY = max(0.05, min(0.95, float(os.environ.get("REACHY_MEMORY_HOP_DECAY", "0.60"))))
GRAPH_WEIGHT = max(0.0, min(2.0, float(os.environ.get("REACHY_MEMORY_GRAPH_WEIGHT", "0.20"))))
GRAPH_MAX_SEEDS = 5
GRAPH_MAX_FANOUT = 24
try:
    GRAPH_HUB_SKIP_DEGREE = max(8, min(10000, int(os.environ.get("REACHY_MEMORY_HUB_SKIP_DEGREE", "40"))))
except (TypeError, ValueError):
    GRAPH_HUB_SKIP_DEGREE = 40
SCHEMA_VERSION = "2"
BT = chr(96)

_lock = threading.RLock()
_ollama_sem = threading.Lock()
_embed_status = {"ready": False, "checked_at": 0.0, "error": None}
_cache: dict = {"stamp": None, "rows": None}


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def today_local() -> str:
    return dt.datetime.now().astimezone().date().isoformat()


def ensure_state_dirs() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------- allowlist

def _canonical_roots() -> dict[str, str]:
    return {k: os.path.realpath(str(p)) for k, p in ALLOWLIST.items()}


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip("/") + "/")


def root_status() -> dict[str, dict]:
    out = {}
    for key, p in ALLOWLIST.items():
        real = os.path.realpath(str(p))
        out[key] = {"path": str(p), "canonical": real, "present": os.path.isdir(real)}
    return out


def _fd_path(fd: int):
    """Real path of an opened descriptor: /proc/self/fd on Linux, F_GETPATH on macOS, else None."""
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        pass
    if sys.platform != "darwin":
        return None
    import fcntl
    try:
        buf = fcntl.fcntl(fd, 50, b"\0" * 1024)  # F_GETPATH (macOS)
    except (OSError, ValueError):
        return None
    return buf.split(b"\0", 1)[0].decode("utf-8", "replace")


def safe_read(path: str, root: str):
    """Open without following a final symlink; verify via the fd that it is inside root."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_BYTES:
            return None
        actual = _fd_path(fd)
        if actual is None:
            actual = path
        if not _under(os.path.realpath(actual), root):
            return None
        data = b""
        while True:
            b = os.read(fd, 1 << 16)
            if not b:
                break
            data += b
        return data.decode("utf-8", "replace"), st.st_mtime
    finally:
        os.close(fd)


def iter_markdown(root_key: str):
    """Yield (relpath, text, mtime) for regular .md files safely inside the allowlisted root."""
    root = _canonical_roots()[root_key]
    if not os.path.isdir(root):
        return
    vault_real = os.path.realpath(str(VAULT))
    if not _under(root, vault_real):
        return  # allowlisted root redirected outside the vault: refuse
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            if e.name.startswith("."):
                continue
            try:
                if e.is_symlink():
                    continue  # never follow symlinks
                if e.is_dir(follow_symlinks=False):
                    real = os.path.realpath(e.path)
                    if _under(real, root):
                        stack.append(real)
                    continue
                if not e.is_file(follow_symlinks=False) or not e.name.endswith(".md"):
                    continue
            except OSError:
                continue
            res = safe_read(e.path, root)
            if res is not None:
                yield os.path.relpath(e.path, root), res[0], res[1]


def check_path_allowed(candidate: str) -> dict:
    """Diagnostic: would the indexer read this path? Used by the allowlist security test."""
    roots = _canonical_roots()
    real = os.path.realpath(candidate)
    is_link = os.path.islink(candidate)
    for key, root in roots.items():
        if _under(real, root) and os.path.isdir(root):
            res = None if is_link else safe_read(real, root)
            ok = res is not None and real.endswith(".md")
            return {"path": candidate, "canonical": real, "root": key, "allowed": bool(ok),
                    "reason": "inside allowlist" if ok else ("symlink refused" if is_link else "not a readable .md inside root")}
    return {"path": candidate, "canonical": real, "root": None, "allowed": False,
            "reason": "outside allowlisted roots"}


# ---------------------------------------------------------------- parsing

_FM = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.S)
_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$", re.M)
_MD_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_WIKI_LINK = re.compile(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")
_WIKI_LINK_ANY = re.compile(r"(!?)\[\[([^\]|]+)(?:\|([^\]]+))?\]\]")
_FENCED_CODE = re.compile(BT * 3 + r".*?" + BT * 3, re.S)
_ASSET_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".pdf", ".mp3", ".wav", ".mp4", ".stl", ".step", ".zip")
_MARKS = re.compile("[" + BT + "*_>#|]+")


def normalize_link_target(raw: str) -> str:
    """Normalize a [[wikilink]] target (strip heading/block anchors, .md suffix, leading/trailing slashes)."""
    t = (raw or "").strip()
    t = t.split("#", 1)[0].split("^", 1)[0].strip()
    t = t.replace("\\", "/").strip("/")
    if not t or ".." in t.split("/"):
        return ""
    low = t.lower()
    if low.endswith(".md"):
        t = t[:-3].strip("/")
        low = t.lower()
    if any(low.endswith(ext) for ext in _ASSET_EXTS):
        return ""
    return re.sub(r"\s+", " ", t)


def extract_wikilinks(body: str) -> list[str]:
    """Extract deduplicated normalized [[wikilink]] targets from markdown body (excluding code/strikethrough/comments)."""
    cleaned = _FENCED_CODE.sub(" ", body or "")
    cleaned = re.sub(r"~~.*?~~", " ", cleaned, flags=re.S)
    cleaned = re.sub(r"<!--.*?-->", " ", cleaned, flags=re.S)
    seen: set[str] = set()
    out: list[str] = []
    for m in _WIKI_LINK_ANY.finditer(cleaned):
        target = normalize_link_target(m.group(2))
        if not target:
            continue
        key = target.lower()
        if key not in seen:
            seen.add(key)
            out.append(target)
    return out


def parse_markdown(text: str, fallback_title: str):
    title = fallback_title
    tags: list[str] = []
    m = _FM.match(text)
    if m:
        fm = m.group(1)
        text = text[m.end():]
        tm = re.search(r"^title:\s*[\"']?(.+?)[\"']?\s*$", fm, re.M)
        if tm:
            title = tm.group(1).strip()
        tg = re.search(r"^tags:\s*\[(.*?)\]", fm, re.M)
        if tg:
            tags = [t.strip().strip("\"'") for t in tg.group(1).split(",") if t.strip()]
        else:
            block = re.search(r"^tags:\s*\n((?:\s*-\s*.+\n?)+)", fm, re.M)
            if block:
                tags = [re.sub(r"^\s*-\s*", "", l).strip().strip("\"'") for l in block.group(1).splitlines() if l.strip()]
    if title == fallback_title:
        h1 = re.search(r"^#\s+(.+)$", text, re.M)
        if h1:
            title = h1.group(1).strip()
    return title, tags, text


def clean_text(s: str) -> str:
    s = _MD_LINK.sub(r"\1", s)
    s = _WIKI_LINK.sub(lambda mm: mm.group(2) or mm.group(1), s)
    s = re.sub(r"~~.*?~~", " ", s)  # struck-through (superseded) text is dropped
    s = re.sub(r"<!--.*?-->", " ", s, flags=re.S)
    s = _MARKS.sub(" ", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def chunk_body(body: str):
    """Split into (heading, text) chunks of roughly CHUNK_TARGET chars, following headings."""
    chunks = []
    heading = ""
    buf: list[str] = []
    size = 0

    def flush():
        nonlocal buf, size
        txt = clean_text("\n".join(buf))
        if txt:
            chunks.append((heading, txt))
        buf, size = [], 0

    for line in body.splitlines():
        hm = _HEADING.match(line)
        if hm:
            flush()
            heading = hm.group(2).strip()
            continue
        if not line.strip() and size >= CHUNK_TARGET:
            flush()
            continue
        buf.append(line)
        size += len(line)
        if size >= CHUNK_TARGET * 2:
            flush()
    flush()
    return chunks


# ---------------------------------------------------------------- database

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
  path TEXT PRIMARY KEY, root TEXT NOT NULL, mtime REAL NOT NULL, hash TEXT NOT NULL,
  title TEXT NOT NULL, indexed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chunks (
  id INTEGER PRIMARY KEY, path TEXT NOT NULL, root TEXT NOT NULL, title TEXT NOT NULL,
  heading TEXT NOT NULL, tags TEXT NOT NULL, body TEXT NOT NULL, hash TEXT NOT NULL,
  mtime REAL NOT NULL, kind TEXT NOT NULL DEFAULT 'file'
);
CREATE INDEX IF NOT EXISTS chunks_path ON chunks(path);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
  title, heading, tags, body, tokenize = 'porter unicode61 remove_diacritics 2'
);
CREATE TABLE IF NOT EXISTS embeddings (
  hash TEXT PRIMARY KEY, model TEXT NOT NULL, dim INTEGER NOT NULL, vec BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS links (
  src_path TEXT NOT NULL, dst_target TEXT NOT NULL, dst_path TEXT, kind TEXT NOT NULL DEFAULT 'wikilink',
  PRIMARY KEY (src_path, dst_target)
);
CREATE INDEX IF NOT EXISTS links_src ON links(src_path);
CREATE INDEX IF NOT EXISTS links_dst_path ON links(dst_path);
CREATE INDEX IF NOT EXISTS links_dst_target ON links(dst_target);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""

_tls = threading.local()
_schema_ready = False
_db_epoch = 0
_schema_lock = threading.Lock()
_CORRUPT_MARKERS = (
    "database disk image is malformed",
    "file is not a database",
    "malformed database schema",
    "quick_check failed",
)


def _fsync_dir(path: Path) -> None:
    """Best-effort fsync on a directory to make atomic renames durable across power loss."""
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _is_corruption_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(m in msg for m in _CORRUPT_MARKERS)
_stats_snapshot: dict = {
    "files": {},
    "chunks": 0,
    "embeddings": 0,
    "links": 0,
    "fts5": True,
    "last_index": None,
    "pending_captures_active": 0,
    "retractions": 0,
    "sessions_stored": 0,
    "ollama_ready": False,
    "ollama_error": None,
}


def _quarantine_corrupt_db() -> None:
    """Move a corrupted derived SQLite index aside so it can be rebuilt cleanly from the vault."""
    stamp = dt.datetime.now().strftime("%Y%m%d%H%M%S")
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(DB_PATH) + suffix)
        if candidate.exists():
            try:
                os.replace(candidate, Path(str(candidate) + ".corrupt." + stamp))
            except OSError:
                try:
                    candidate.unlink()
                except OSError:
                    pass


def _open_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=10, check_same_thread=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA wal_autocheckpoint=200")
    return conn


def close_thread_db() -> None:
    conn = getattr(_tls, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass
        _tls.conn = None
        _tls.epoch = -1


def db() -> sqlite3.Connection:
    global _schema_ready, _db_epoch
    conn = getattr(_tls, "conn", None)
    if conn is not None and getattr(_tls, "epoch", -1) != _db_epoch:
        close_thread_db()
        conn = None
    if conn is None:
        ensure_state_dirs()
        try:
            conn = _open_connection()
            if not _schema_ready:
                with _schema_lock:
                    if not _schema_ready:
                        chk = conn.execute("PRAGMA quick_check").fetchone()
                        if not chk or chk[0] != "ok":
                            raise sqlite3.DatabaseError("quick_check failed")
                        conn.executescript(SCHEMA)
                        _schema_ready = True
        except sqlite3.DatabaseError as exc:
            if not _is_corruption_error(exc):
                try:
                    if conn is not None:
                        conn.close()
                except sqlite3.Error:
                    pass
                raise
            try:
                if conn is not None:
                    conn.close()
            except sqlite3.Error:
                pass
            with _lock:
                with _schema_lock:
                    _quarantine_corrupt_db()
                    _db_epoch += 1
                    _schema_ready = False
                    conn = _open_connection()
                    conn.executescript(SCHEMA)
                    _schema_ready = True
        _tls.conn = conn
        _tls.epoch = _db_epoch
    return conn


def checkpoint_wal() -> None:
    try:
        with _lock:
            db().execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error:
        pass


def sha(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def _delete_path(c: sqlite3.Connection, path: str) -> None:
    ids = [r[0] for r in c.execute("SELECT id FROM chunks WHERE path=?", (path,))]
    for i in ids:
        c.execute("DELETE FROM chunks_fts WHERE rowid=?", (i,))
    c.execute("DELETE FROM chunks WHERE path=?", (path,))
    c.execute("DELETE FROM links WHERE src_path=?", (path,))
    c.execute("UPDATE links SET dst_path=NULL WHERE dst_path=?", (path,))
    c.execute("DELETE FROM files WHERE path=?", (path,))


def _insert_chunk(c, path, root, title, heading, tags, body, mtime, kind="file") -> None:
    h = sha(title + "\n" + heading + "\n" + body)
    cur = c.execute(
        "INSERT INTO chunks(path, root, title, heading, tags, body, hash, mtime, kind) VALUES (?,?,?,?,?,?,?,?,?)",
        (path, root, title, heading, tags, body, h, mtime, kind))
    c.execute("INSERT INTO chunks_fts(rowid, title, heading, tags, body) VALUES (?,?,?,?,?)",
              (cur.lastrowid, title, heading, tags, body))


def index_file(c, root_key: str, rel: str, text: str, mtime: float, force=False) -> bool:
    path = root_key + ":" + rel
    h = sha(text)
    row = c.execute("SELECT mtime, hash FROM files WHERE path=?", (path,)).fetchone()
    if row and not force and row["hash"] == h:
        if row["mtime"] != mtime:
            c.execute("UPDATE files SET mtime=? WHERE path=?", (mtime, path))
            c.execute("UPDATE chunks SET mtime=? WHERE path=?", (mtime, path))
        return False
    _delete_path(c, path)
    title, tags, body = parse_markdown(text, Path(rel).stem.replace("-", " "))
    tagstr = " ".join(tags)
    for heading, txt in (chunk_body(body) or [("", "")]):
        _insert_chunk(c, path, root_key, title, heading, tagstr, txt, mtime)
    for target in extract_wikilinks(body):
        c.execute("INSERT OR IGNORE INTO links(src_path, dst_target, dst_path, kind) VALUES (?,?,NULL,'wikilink')",
                  (path, target))
    c.execute("INSERT INTO files(path, root, mtime, hash, title, indexed_at) VALUES (?,?,?,?,?,?)",
              (path, root_key, mtime, h, title, now_iso()))
    return True


def resolve_links(c: sqlite3.Connection) -> int:
    """Resolve normalized [[wikilink]] targets to allowlisted files in the index (never outside files table)."""
    rows = c.execute("SELECT path, root, title FROM files").fetchall()
    by_full: dict[str, list[tuple[str, str]]] = {}
    by_stem: dict[str, list[tuple[str, str]]] = {}
    by_title: dict[str, list[tuple[str, str]]] = {}
    for r in rows:
        path = r["path"]
        root = r["root"]
        title = r["title"]
        rel = path.split(":", 1)[1] if ":" in path else path
        rel_no_ext = rel[:-3] if rel.lower().endswith(".md") else rel
        full_no_ext = (root + ":" + rel_no_ext).lower()
        by_full.setdefault(full_no_ext, []).append((root, path))
        by_full.setdefault(rel_no_ext.lower(), []).append((root, path))
        stem = Path(rel_no_ext).name
        by_stem.setdefault(stem.lower(), []).append((root, path))
        nstem = norm(stem)
        if nstem:
            by_stem.setdefault(nstem, []).append((root, path))
        ntitle = norm(title)
        if ntitle:
            by_title.setdefault(ntitle, []).append((root, path))

    def _pick(cands: list[tuple[str, str]] | None, src_root: str, src_path: str) -> str | None:
        if not cands:
            return None
        valid = [(rt, pt) for rt, pt in cands if pt != src_path]
        if not valid:
            return None
        valid.sort(key=lambda item: (0 if item[0] == src_root else 1, len(item[1]), item[1]))
        return valid[0][1]

    link_rows = c.execute("SELECT src_path, dst_target, dst_path FROM links").fetchall()
    resolved = 0
    for lr in link_rows:
        src_path = lr["src_path"]
        src_root = src_path.split(":", 1)[0] if ":" in src_path else ""
        t_low = lr["dst_target"].lower()
        t_norm = norm(lr["dst_target"])
        dst = (
            _pick(by_full.get(t_low), src_root, src_path)
            or _pick(by_stem.get(t_low), src_root, src_path)
            or _pick(by_stem.get(t_norm), src_root, src_path)
            or _pick(by_title.get(t_norm), src_root, src_path)
        )
        if dst != lr["dst_path"]:
            c.execute("UPDATE links SET dst_path=? WHERE src_path=? AND dst_target=?",
                      (dst, src_path, lr["dst_target"]))
        if dst is not None:
            resolved += 1
    return resolved


def iter_markdown_meta(root_key: str):
    """Yield (relpath, abs_path, root, mtime) without reading file contents yet."""
    root = _canonical_roots()[root_key]
    if not os.path.isdir(root):
        return
    vault_real = os.path.realpath(str(VAULT))
    if not _under(root, vault_real):
        return
    stack = [root]
    while stack:
        d = stack.pop()
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            if e.name.startswith("."):
                continue
            try:
                if e.is_symlink():
                    continue
                if e.is_dir(follow_symlinks=False):
                    real = os.path.realpath(e.path)
                    if _under(real, root):
                        stack.append(real)
                    continue
                if not e.is_file(follow_symlinks=False) or not e.name.endswith(".md"):
                    continue
                st = e.stat(follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            yield os.path.relpath(e.path, root), e.path, root, st.st_mtime


def reindex(force: bool = False) -> dict:
    """Incremental reindex of allowlisted roots + pending captures (skips unchanged mtimes)."""
    t0 = time.perf_counter()
    st = {"changed": 0, "removed": 0, "files": 0}
    c = db()
    sv_row = c.execute("SELECT v FROM meta WHERE k='schema_version'").fetchone()
    needs_migration = (sv_row is None) or (sv_row[0] != SCHEMA_VERSION)
    if needs_migration:
        force = True
    known = {r["path"]: r["mtime"] for r in c.execute("SELECT path, mtime FROM files WHERE root IN (" + ",".join("?" * len(ALLOWLIST)) + ")",
                                                    tuple(ALLOWLIST))}
    seen = set()
    to_update = []
    for root_key in ALLOWLIST:
        for rel, abs_path, root, mtime in iter_markdown_meta(root_key):
            key = root_key + ":" + rel
            seen.add(key)
            st["files"] += 1
            if force or known.get(key) != mtime:
                res = safe_read(abs_path, root)
                if res is not None:
                    to_update.append((root_key, rel, res[0], res[1]))
    to_remove = set(known) - seen
    did_write = False
    if to_update or to_remove:
        with _lock:
            with c:
                for root_key, rel, text, mtime in to_update:
                    if index_file(c, root_key, rel, text, mtime, force=force):
                        st["changed"] += 1
                for path in to_remove:
                    _delete_path(c, path)
                    st["removed"] += 1
                c.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('last_index', ?)", (now_iso(),))
                did_write = True
    with _lock:
        with c:
            if did_write or force or needs_migration:
                st["links"] = resolve_links(c)
                c.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
                did_write = True
            else:
                st["links"] = c.execute("SELECT COUNT(*) FROM links WHERE dst_path IS NOT NULL").fetchone()[0]
            if sync_captures(c):
                did_write = True
    if did_write:
        _cache["stamp"] = None
        checkpoint_wal()
    refresh_snapshot()
    st["ms"] = round((time.perf_counter() - t0) * 1000, 1)
    return st


# ---------------------------------------------------------------- captures / retractions

def read_jsonl(path: Path) -> list[dict]:
    out = []
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict):
                    out.append(rec)
    except (FileNotFoundError, UnicodeDecodeError):
        pass
    return out


def append_jsonl(path: Path, obj: dict) -> None:
    ensure_state_dirs()
    fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        while data:
            data = data[os.write(fd, data):]
        os.fsync(fd)
    finally:
        os.close(fd)


def read_retracted() -> dict:
    try:
        with open(RETRACTED_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
            if isinstance(d, dict):
                d.setdefault("ids", [])
                d.setdefault("queries", [])
                d.setdefault("retractions", [])
                return d
    except (FileNotFoundError, json.JSONDecodeError):
        pass
    return {"ids": [], "queries": [], "retractions": []}


def write_retracted(d: dict) -> None:
    ensure_state_dirs()
    tmp = RETRACTED_PATH.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, RETRACTED_PATH)
    _fsync_dir(RETRACTED_PATH.parent)


def retracted_matchers(retracted: dict) -> list[tuple[str, list[str]]]:
    """(normalized phrase, content terms) for every retraction query."""
    out = []
    for q in retracted.get("queries", []):
        nq = norm(q) if isinstance(q, str) else ""
        if nq:
            out.append((nq, query_terms(q)))
    return out


def is_retracted_text(nblob: str, matchers: list) -> bool:
    """True if normalized text contains a forgotten phrase or every content term of one."""
    for nq, terms in matchers:
        if nq in nblob:
            return True
        if terms and all(t in nblob for t in terms):
            return True
    return False


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").lower()
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", s)).strip()


def all_captures() -> list[dict]:
    """Pending captures with current status folded in (later status lines win)."""
    caps: dict[str, dict] = {}
    for rec in read_jsonl(PENDING_PATH):
        cid = rec.get("id")
        if not cid:
            continue
        if rec.get("type", "capture") == "capture":
            caps[cid] = dict(rec, status=rec.get("status", "active"), exported=False)
        elif cid in caps:
            if rec.get("status"):
                caps[cid]["status"] = rec["status"]
            if rec.get("exported"):
                caps[cid]["exported"] = True
            if rec.get("consolidated_at"):
                caps[cid]["consolidated_at"] = rec["consolidated_at"]
    return list(caps.values())


def active_captures() -> list[dict]:
    """Captures still in play: active, or exported to the vault flusher but not yet seen consolidated."""
    retracted = set(read_retracted()["ids"])
    return [c for c in all_captures()
            if c.get("status") in ("active", "exported") and c["id"] not in retracted]


def sync_captures(c: sqlite3.Connection) -> None:
    """Mirror active pending captures into the chunk index (kind='capture')."""
    want = {"capture:" + x["id"]: x for x in active_captures()}
    have = {r[0] for r in c.execute("SELECT DISTINCT path FROM chunks WHERE kind='capture'")}
    changed = False
    for path in have - set(want):
        ids = [r[0] for r in c.execute("SELECT id FROM chunks WHERE path=?", (path,))]
        for i in ids:
            c.execute("DELETE FROM chunks_fts WHERE rowid=?", (i,))
        c.execute("DELETE FROM chunks WHERE path=?", (path,))
        changed = True
    for path, cap in want.items():
        if path in have:
            continue
        ts = cap.get("ts", now_iso())
        try:
            mtime = dt.datetime.fromisoformat(ts).timestamp()
        except ValueError:
            mtime = time.time()
        cat = cap.get("category", "fact")
        _insert_chunk(c, path, CAPTURE_ROOT, "Reachy memory capture", cat, cat, cap.get("fact", ""), mtime, kind="capture")
        changed = True
    if changed:
        _cache["stamp"] = None
    return changed


def live_index_captures() -> float:
    t0 = time.perf_counter()
    with _lock:
        c = db()
        with c:
            sync_captures(c)
    return (time.perf_counter() - t0) * 1000


# ---------------------------------------------------------------- embeddings

def _ollama_embed(texts: list[str], prefix: str, timeout: float) -> list[list[float]]:
    body = json.dumps({"model": EMBED_MODEL, "input": [prefix + t for t in texts],
                       "keep_alive": "30m"}).encode()
    req = urllib.request.Request(OLLAMA_URL + "/api/embed", data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read().decode())
    return d["embeddings"]


def ollama_ready(max_age=30.0) -> bool:
    if time.time() - _embed_status["checked_at"] < max_age:
        return _embed_status["ready"]
    try:
        with urllib.request.urlopen(OLLAMA_URL + "/api/tags", timeout=1.0) as r:
            names = [m.get("name", "") for m in json.loads(r.read().decode()).get("models", [])]
        ok = any(n.split(":")[0] == EMBED_MODEL for n in names)
        _embed_status.update(ready=ok, error=None if ok else "model not installed")
    except Exception as e:  # noqa: BLE001
        _embed_status.update(ready=False, error=type(e).__name__)
    _embed_status["checked_at"] = time.time()
    return _embed_status["ready"]


def embed_missing(limit_batches: int = 1000) -> int:
    """Embed chunks lacking a cached vector (cache key = content hash). Background use."""
    if not ollama_ready():
        return 0
    done = 0
    for _ in range(limit_batches):
        with _lock:
            rows = db().execute(
                "SELECT DISTINCT c.hash, c.title, c.heading, c.body FROM chunks c "
                "LEFT JOIN embeddings e ON e.hash=c.hash AND e.model=? WHERE e.hash IS NULL LIMIT ?",
                (EMBED_MODEL, EMBED_BATCH)).fetchall()
        if not rows:
            break
        texts = [(r["title"] + " - " + r["heading"] + ": " + r["body"])[:2000] for r in rows]
        try:
            with _ollama_sem:
                vecs = _ollama_embed(texts, "search_document: ", timeout=60)
        except Exception as e:  # noqa: BLE001
            _embed_status.update(ready=False, error=type(e).__name__, checked_at=time.time())
            break
        with _lock:
            c = db()
            with c:
                for r, v in zip(rows, vecs):
                    a = array.array("f", v)
                    n = math.sqrt(sum(x * x for x in a)) or 1.0
                    a = array.array("f", [x / n for x in a])
                    c.execute("INSERT OR REPLACE INTO embeddings(hash, model, dim, vec) VALUES (?,?,?,?)",
                              (r["hash"], EMBED_MODEL, len(a), a.tobytes()))
                    done += 1
        _cache["stamp"] = None
    if done:
        checkpoint_wal()
        refresh_snapshot()
    return done


def query_embedding(query: str, cutoff_s: float = EMBED_CUTOFF_S):
    """Return (vector, reason). Hard cutoff covers waiting for the Ollama lock and the HTTP call."""
    deadline = time.perf_counter() + cutoff_s
    if not _ollama_sem.acquire(timeout=cutoff_s):
        return None, "ollama_busy"
    result: dict = {}

    def work():
        try:
            remaining = max(0.05, deadline - time.perf_counter())
            v = _ollama_embed([query[:1000]], "search_query: ", timeout=remaining)[0]
            a = array.array("f", v)
            n = math.sqrt(sum(x * x for x in a)) or 1.0
            result["vec"] = array.array("f", [x / n for x in a])
        except Exception as e:  # noqa: BLE001
            result["err"] = type(e).__name__
        finally:
            _ollama_sem.release()

    th = threading.Thread(target=work, daemon=True)
    th.start()
    th.join(max(0.0, deadline - time.perf_counter()))
    if th.is_alive():
        return None, "embed_timeout"
    if "vec" in result:
        return result["vec"], "ok"
    return None, "embed_error:" + result.get("err", "?")


# ---------------------------------------------------------------- search

STOP = set("""a an the and or but if of to in on at by for with about from as is are was were be been being
do does did doing have has had i me my we our you your he she it its they them their this that these those
what which who whom whose when where why how can could should would will shall may might must not no yes
reachy owner tell know remember recall said say whats did any some there here""".split())


def query_terms(q: str) -> list[str]:
    words = re.findall(r"[\w']+", q.lower())
    terms = [w.strip("'") for w in words if len(w.strip("'")) > 1 and w not in STOP]
    return terms or [w for w in words if w]


def _fts_query(terms: list[str]) -> str:
    return " OR ".join('"' + t.replace('"', "") + '"' for t in terms)


def _scope_roots(scope: str) -> tuple:
    """Vault roots searched for a scope, plus the pending-capture root for "all" and "reachy"."""
    if scope == "all" or (scope not in ALLOWLIST and scope != "reachy"):
        return tuple(dict.fromkeys([*ALLOWLIST, "reachy", CAPTURE_ROOT]))
    if scope == "reachy":
        return ("reachy", CAPTURE_ROOT)
    return (scope,)


def _norm_scope(scope) -> str:
    scope = str(scope or "all").strip().lower()
    if scope == "all":
        return "all"
    if scope in ALLOWLIST or scope == "reachy":
        return scope
    return "all"


_np = None
_np_checked = False


def _get_numpy():
    global _np, _np_checked
    if not _np_checked:
        _np_checked = True
        try:
            import numpy as np_mod  # optional: vectorized cosine; pure-Python fallback otherwise
            _np = np_mod
        except Exception:  # noqa: BLE001
            _np = None
    return _np


def _vector_cache():
    """Cached (ids, roots, matrix) of normalized chunk embeddings. Matrix is numpy when available."""
    c = db()
    stamp = (c.execute("SELECT COUNT(*) FROM chunks").fetchone()[0],
             c.execute("SELECT COUNT(*) FROM embeddings WHERE model=?", (EMBED_MODEL,)).fetchone()[0],
             c.execute("SELECT COALESCE(MAX(id),0) FROM chunks").fetchone()[0])
    if _cache["stamp"] == stamp and _cache["rows"] is not None:
        return _cache["rows"]
    rows = c.execute(
        "SELECT c.id, c.root, e.vec FROM chunks c JOIN embeddings e ON e.hash=c.hash AND e.model=?",
        (EMBED_MODEL,)).fetchall()
    ids = [r["id"] for r in rows]
    roots = [r["root"] for r in rows]
    np_mod = _get_numpy() if rows else None
    if np_mod is not None and rows:
        dim = len(rows[0]["vec"]) // 4
        mat = np_mod.frombuffer(b"".join(r["vec"] for r in rows), dtype=np_mod.float32).reshape(len(rows), dim)
        out = (ids, roots, mat)
    else:
        out = (ids, roots, [array.array("f", r["vec"]) for r in rows])
    _cache["stamp"] = stamp
    _cache["rows"] = out
    return out


def _vector_scores(qv):
    ids, roots, mat = _vector_cache()
    np_mod = _get_numpy() if not isinstance(mat, list) else None
    if np_mod is not None and not isinstance(mat, list):
        q = np_mod.frombuffer(qv.tobytes(), dtype=np_mod.float32)
        if mat.shape[1] != len(q):
            return []
        sims = mat @ q
        return list(zip(sims.tolist(), ids, roots))
    out = []
    for cid, root, v in zip(ids, roots, mat):
        if len(v) != len(qv):
            continue
        out.append((sum(a * b for a, b in zip(qv, v)), cid, root))
    return out


def snippet_for(body: str, terms: list[str], limit: int = 220) -> str:
    text = body.strip()
    if len(text) <= limit:
        return text
    low = text.lower()
    pos = -1
    for t in terms:
        p = low.find(t[: max(4, len(t) - 2)])
        if p != -1 and (pos == -1 or p < pos):
            pos = p
    start = 0 if pos <= 60 else max(0, pos - 60)
    if start:
        sp = text.find(" ", start)
        start = sp + 1 if sp != -1 else start
    s = text[start:start + limit]
    if start + limit < len(text):
        sp = s.rfind(" ")
        if sp > limit * 0.6:
            s = s[:sp]
    s = s.strip()
    return ("..." if start else "") + s + ("..." if start + limit < len(text) else "")


def _chunk_suppressed(row, rq: list, rids: list[str]) -> bool:
    blob = norm(row["title"] + " " + row["heading"] + " " + row["body"])
    if is_retracted_text(blob, rq):
        return True
    if any(i in row["body"] for i in rids):
        return True
    return False


def _allowed_chunks_for_path(c: sqlite3.Connection, path: str, rq: list, rids: list[str],
                             cache: dict[str, list]) -> list:
    """Return non-retracted chunks for a path; returns [] if the path title or all chunks are retracted."""
    if path in cache:
        return cache[path]
    rows = c.execute("SELECT * FROM chunks WHERE path=? ORDER BY id", (path,)).fetchall()
    if not rows:
        cache[path] = []
        return []
    # If the note title itself is retracted, suppress the entire note so it cannot return or bridge.
    if rq and is_retracted_text(norm(rows[0]["title"]), rq):
        cache[path] = []
        return []
    allowed = [r for r in rows if not _chunk_suppressed(r, rq, rids)]
    cache[path] = allowed
    return allowed


def _best_chunk_for_path(rows: list, terms: list[str]):
    """Pick the most relevant non-retracted chunk from a graph-expanded note."""
    if len(rows) == 1 or not terms:
        return rows[0]
    best = rows[0]
    best_hits = -1
    for r in rows:
        low = (r["title"] + " " + r["heading"] + " " + r["body"]).lower()
        hits = sum(1 for t in terms if t in low)
        if hits > best_hits:
            best_hits = hits
            best = r
    return best


def _batch_graph_neighbors(c: sqlite3.Connection, paths: list[str], roots: tuple, ph: str,
                           edge_cache: dict[str, list[tuple[str, float]]]) -> None:
    """Populate edge_cache with (neighbor_path, dir_weight) in 2 batched SQL queries (forward=1.0, backlink=0.75)."""
    missing = [p for p in paths if p not in edge_cache]
    if not missing:
        return
    mph = ",".join("?" * len(missing))
    adj: dict[str, dict[str, float]] = {p: {} for p in missing}
    for row in c.execute(
        "SELECT l.src_path, l.dst_path FROM links l JOIN files f ON f.path=l.dst_path "
        "WHERE l.src_path IN (" + mph + ") AND l.dst_path IS NOT NULL AND f.root IN (" + ph + ") "
        "ORDER BY l.src_path, l.dst_path",
        (*missing, *roots),
    ):
        s, d = row[0], row[1]
        if s != d and d not in adj[s] and len(adj[s]) < GRAPH_MAX_FANOUT:
            adj[s][d] = 1.0
    for row in c.execute(
        "SELECT l.dst_path, l.src_path FROM links l JOIN files f ON f.path=l.src_path "
        "WHERE l.dst_path IN (" + mph + ") AND f.root IN (" + ph + ") "
        "ORDER BY l.dst_path, l.src_path",
        (*missing, *roots),
    ):
        d, s = row[0], row[1]
        if d != s and s not in adj[d] and len(adj[d]) < GRAPH_MAX_FANOUT:
            adj[d][s] = 0.75
    for p, nbs in adj.items():
        edge_cache[p] = list(nbs.items())


def _batch_node_degrees(c: sqlite3.Connection, paths: list[str], roots: tuple, ph: str,
                        deg_cache: dict[str, int]) -> None:
    """Populate deg_cache with true total distinct link degree (out + in) within roots."""
    missing = [p for p in dict.fromkeys(paths) if p not in deg_cache]
    if not missing:
        return
    batch_size = max(1, 500 - len(roots))
    totals: dict[str, int] = {p: 0 for p in missing}
    for i in range(0, len(missing), batch_size):
        chunk = missing[i:i + batch_size]
        mph = ",".join("?" * len(chunk))
        for row in c.execute(
            "SELECT l.src_path, COUNT(DISTINCT l.dst_path) FROM links l JOIN files f ON f.path=l.dst_path "
            "WHERE l.src_path IN (" + mph + ") AND l.dst_path IS NOT NULL AND l.dst_path != l.src_path "
            "AND f.root IN (" + ph + ") GROUP BY l.src_path",
            (*chunk, *roots),
        ):
            totals[row[0]] = totals.get(row[0], 0) + int(row[1])
        for row in c.execute(
            "SELECT l.dst_path, COUNT(DISTINCT l.src_path) FROM links l JOIN files f ON f.path=l.src_path "
            "WHERE l.dst_path IN (" + mph + ") AND l.src_path != l.dst_path "
            "AND f.root IN (" + ph + ") GROUP BY l.dst_path",
            (*chunk, *roots),
        ):
            totals[row[0]] = totals.get(row[0], 0) + int(row[1])
    deg_cache.update(totals)


def search(
    query: str,
    scope: str = "all",
    limit: int = 3,
    use_vectors: bool = True,
    graph_hops: int | None = None,
    hop_decay: float | None = None,
    graph_weight: float | None = None,
) -> dict:
    t0 = time.perf_counter()
    scope = _norm_scope(scope)
    try:
        limit = int(limit or 3)
    except (TypeError, ValueError):
        limit = 3
    limit = max(1, min(limit, 5))
    try:
        hops = GRAPH_HOPS_DEFAULT if graph_hops is None else int(graph_hops)
    except (TypeError, ValueError):
        hops = GRAPH_HOPS_DEFAULT
    hops = max(0, min(hops, 2))
    decay = GRAPH_HOP_DECAY if hop_decay is None else max(0.05, min(0.95, float(hop_decay)))
    gweight = GRAPH_WEIGHT if graph_weight is None else max(0.0, min(2.0, float(graph_weight)))

    roots = _scope_roots(scope)
    terms = query_terms(query)
    c = db()
    ph = ",".join("?" * len(roots))
    fts_rank: list = []
    if terms:
        try:
            rows = c.execute(
                "SELECT c.id FROM chunks_fts f JOIN chunks c ON c.id=f.rowid "
                "WHERE chunks_fts MATCH ? AND c.root IN (" + ph + ") "
                "ORDER BY bm25(chunks_fts, 6.0, 3.0, 2.0, 1.0) LIMIT 40",
                (_fts_query(terms), *roots)).fetchall()
            fts_rank = [r[0] for r in rows]
        except sqlite3.Error:
            fts_rank = []
    t_fts = (time.perf_counter() - t0) * 1000

    mode = "fts5"
    vec_rank: list = []
    reason = "disabled"
    if use_vectors and query.strip():
        qv, reason = query_embedding(query)
        if qv is not None:
            scored = sorted(((sim, cid) for sim, cid, root in _vector_scores(qv) if root in roots), reverse=True)
            vec_rank = [cid for s, cid in scored[:40] if s >= 0.45]
            mode = "hybrid"

    fused: dict[int, float] = {}
    for rank, cid in enumerate(fts_rank):
        fused[cid] = fused.get(cid, 0.0) + 1.0 / (RRF_K + rank + 1)
    for rank, cid in enumerate(vec_rank):
        fused[cid] = fused.get(cid, 0.0) + 1.0 / (RRF_K + rank + 1)
    order = sorted(fused, key=lambda k: fused[k], reverse=True)

    retracted = read_retracted()
    rq = retracted_matchers(retracted)
    rids = [i for i in retracted.get("ids", []) if isinstance(i, str) and i]

    # Build direct path candidates (strictly suppressing retracted chunks/notes before any graph expansion).
    path_score: dict[str, float] = {}
    path_row: dict[str, sqlite3.Row] = {}
    path_hop: dict[str, int] = {}
    path_via: dict[str, list[str]] = {}
    seed_paths: list[tuple[str, float]] = []
    path_chunks_cache: dict[str, list] = {}

    for cid in order:
        r = c.execute("SELECT * FROM chunks WHERE id=?", (cid,)).fetchone()
        if r is None:
            continue
        if _chunk_suppressed(r, rq, rids):
            continue
        p = r["path"]
        if p in path_score:
            continue
        sc = fused[cid]
        path_score[p] = sc
        path_row[p] = r
        path_hop[p] = 0
        path_via[p] = []
        if r["kind"] == "file" and len(seed_paths) < GRAPH_MAX_SEEDS:
            seed_paths.append((p, sc))

    # Optional 1-2 hop bidirectional wikilink/backlink traversal with cycle prevention & tombstone checks.
    t_graph_start = time.perf_counter()
    expanded_paths: set[str] = set()
    if hops > 0 and seed_paths:
        direct_paths = set(path_score.keys())
        edge_cache: dict[str, list[tuple[str, float]]] = {}
        deg_cache: dict[str, int] = {}
        # Pre-batch hop-1 neighbors and true degrees for all seeds in one shot.
        valid_seeds = [
            (sp, sc) for sp, sc in seed_paths
            if _allowed_chunks_for_path(c, sp, rq, rids, path_chunks_cache)
        ]
        seed_only_paths = [sp for sp, _ in valid_seeds]
        _batch_graph_neighbors(c, seed_only_paths, roots, ph, edge_cache)
        _batch_node_degrees(c, seed_only_paths, roots, ph, deg_cache)
        if hops >= 2:
            hop1_all = list(dict.fromkeys(
                nb for sp, _ in valid_seeds for nb, _ in edge_cache.get(sp, [])
            ))
            _batch_node_degrees(c, hop1_all, roots, ph, deg_cache)
            # Do not bridge hop-2 through high-degree mega-hubs (e.g. topic indexes / lint logs).
            hop1_expandable = [nb for nb in hop1_all if deg_cache.get(nb, 0) <= GRAPH_HUB_SKIP_DEGREE]
            _batch_graph_neighbors(c, hop1_expandable, roots, ph, edge_cache)

        top_direct_path = min(direct_paths, key=lambda p: (-path_score[p], p)) if direct_paths else None
        top_direct = path_score[top_direct_path] if top_direct_path else 0.0
        top_direct_low = ""
        top_direct_is_strong = False
        if top_direct_path:
            tr = path_row[top_direct_path]
            td_chunks = _allowed_chunks_for_path(c, top_direct_path, rq, rids, path_chunks_cache)
            if td_chunks:
                top_direct_low = " ".join(
                    (x["title"] + " " + x["heading"] + " " + x["body"]).lower() for x in td_chunks
                )
            else:
                top_direct_low = (tr["title"] + " " + tr["heading"] + " " + tr["body"]).lower()
            matched_top = sum(1 for t in terms if t in top_direct_low) if terms else 0
            is_hybrid_hit = top_direct > (1.0 / (RRF_K + 1)) * 1.15
            top_direct_is_strong = is_hybrid_hit or (bool(terms) and matched_top == len(terms))

        # Degree-normalized max-path scoring (with bounded multi-seed reinforcement) prevents
        # high-degree hubs from drowning out specific leaf answers.
        graph_best: dict[str, float] = {}
        graph_hits: dict[str, int] = {}
        graph_row_map: dict[str, sqlite3.Row] = {}
        graph_hop_map: dict[str, int] = {}
        graph_via_map: dict[str, list[str]] = {}
        graph_novel_vs_top: dict[str, bool] = {}

        for seed_path, seed_sc in valid_seeds:
            visited: set[str] = {seed_path}
            frontier: list[tuple[str, int]] = [(seed_path, 0)]
            while frontier:
                cur_path, depth = frontier.pop(0)
                if depth >= hops:
                    continue
                cur_deg = deg_cache.get(cur_path, 0)
                if depth >= 1 and cur_deg > GRAPH_HUB_SKIP_DEGREE:
                    continue
                nbs = edge_cache.get(cur_path, [])
                if not nbs:
                    continue
                next_depth = depth + 1
                deg_norm = 1.0 / math.sqrt(max(1, cur_deg or len(nbs)))
                base_contrib = seed_sc * gweight * (decay ** next_depth) * deg_norm
                for nb, dir_w in nbs:
                    if nb in visited:
                        continue
                    visited.add(nb)
                    nb_chunks = _allowed_chunks_for_path(c, nb, rq, rids, path_chunks_cache)
                    if not nb_chunks:
                        # Tombstoned/retracted note: never return and never bridge through it.
                        continue
                    best_nb = _best_chunk_for_path(nb_chunks, terms)
                    lex_bonus = 0.0
                    if terms:
                        cur_chunks = _allowed_chunks_for_path(c, cur_path, rq, rids, path_chunks_cache)
                        low_cur = " ".join((x["title"] + " " + x["body"]).lower() for x in cur_chunks) if cur_chunks else ""
                        low_nb = (best_nb["title"] + " " + best_nb["heading"] + " " + best_nb["body"]).lower()
                        matched_terms = sum(1 for t in terms if t in low_nb)
                        novel_terms = sum(1 for t in terms if t in low_nb and t not in low_cur)
                        if matched_terms or novel_terms:
                            lex_bonus = base_contrib * (0.40 * (matched_terms / len(terms)) + 1.20 * (novel_terms / len(terms)))
                        if top_direct_low and any(t in low_nb and t not in top_direct_low for t in terms):
                            graph_novel_vs_top[nb] = True
                    contrib = (base_contrib + lex_bonus) * dir_w
                    graph_hits[nb] = graph_hits.get(nb, 0) + 1
                    if contrib > graph_best.get(nb, 0.0):
                        graph_best[nb] = contrib
                        graph_row_map[nb] = best_nb
                    if nb not in graph_hop_map or next_depth < graph_hop_map[nb]:
                        graph_hop_map[nb] = next_depth
                    vias = graph_via_map.setdefault(nb, [])
                    if cur_path not in vias and len(vias) < 3:
                        vias.append(cur_path)
                    if next_depth < hops:
                        frontier.append((nb, next_depth))

        # Fetch true total degrees for all discovered candidates (including hop-2 nodes)
        # so high-degree hubs are damped accurately at every hop.
        _batch_node_degrees(c, list(graph_best.keys()), roots, ph, deg_cache)

        # Rank graph-discovered candidates by their hop-decayed, degree-normalized propagation score
        # and fuse via Reciprocal Rank Fusion on the same RRF_K scale as FTS5 + vector RRF.
        scored_graph: list[tuple[float, str]] = []
        for nb, best_sc in graph_best.items():
            reinforce = 1.0 + 0.10 * min(2, graph_hits.get(nb, 1) - 1)
            nb_deg = deg_cache.get(nb, 1)
            hub_damp = 1.0 / math.sqrt(max(1, nb_deg)) if nb_deg > 1 else 1.0
            scored_graph.append((best_sc * reinforce * hub_damp, nb))
        scored_graph.sort(key=lambda item: (-item[0], graph_hop_map.get(item[1], 2), item[1]))

        for grank, (_, nb) in enumerate(scored_graph):
            g_rrf = gweight * (1.0 / (15 + grank + 1))
            if nb in direct_paths:
                boosted = path_score[nb] + g_rrf
                # Protect a strong direct #1 hit from being displaced by a linked neighbor
                # unless the neighbor contributes query terms that #1 lacks.
                if (
                    top_direct_path
                    and top_direct_is_strong
                    and nb != top_direct_path
                    and path_score[nb] < top_direct
                    and not graph_novel_vs_top.get(nb, False)
                ):
                    boosted = max(path_score[nb], min(boosted, top_direct * 0.99))
                path_score[nb] = boosted
                for vp in graph_via_map.get(nb, []):
                    if vp not in path_via[nb] and len(path_via[nb]) < 3:
                        path_via[nb].append(vp)
            else:
                # Pure graph-expanded discovery: conservative RRF band strictly below strong
                # direct hits, surfacing in slots 2-K or when direct hits are sparse/weak.
                hop_penalty = 1 if graph_hop_map.get(nb, 1) == 1 else 2
                raw_g = (0.95 + 0.25 * gweight) * (1.0 / (RRF_K + grank + hop_penalty))
                path_score[nb] = min(raw_g, top_direct * 0.97) if top_direct > 0.0 else raw_g
                path_row[nb] = graph_row_map[nb]
                path_hop[nb] = graph_hop_map[nb]
                path_via[nb] = graph_via_map.get(nb, [])
                expanded_paths.add(nb)
    t_graph = (time.perf_counter() - t_graph_start) * 1000

    ranked_paths = sorted(path_score, key=lambda p: (-path_score[p], path_hop.get(p, 0), p))
    results = []
    total = 0
    for p in ranked_paths:
        r = path_row[p]
        if _chunk_suppressed(r, rq, rids):
            continue
        snip = snippet_for(r["body"], terms) or snippet_for(r["heading"] or r["title"], terms)
        if not snip:
            continue
        title = r["title"] if not r["heading"] or r["heading"] == r["title"] else r["title"] + " / " + r["heading"]
        title = title[:80]
        add = len(snip) + len(title)
        if results and total + add > 800:
            break
        total += add
        results.append({
            "title": title,
            "source": r["path"],
            "updated": dt.datetime.fromtimestamp(r["mtime"]).astimezone().date().isoformat(),
            "snippet": snip,
            "hop": path_hop.get(p, 0),
            "via": path_via.get(p, []),
        })
        if len(results) >= limit:
            break
    return {"ok": True, "query": query, "scope": scope, "mode": mode,
            "vector_status": "ok" if mode == "hybrid" else reason,
            "graph_hops": hops,
            "graph_expanded": len(expanded_paths),
            "results": results, "count": len(results),
            "fts_ms": round(t_fts, 1),
            "graph_ms": round(t_graph, 2),
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1)}


# ---------------------------------------------------------------- brief

BRIEF_CAP = 2400
BRIEF_HEADER = "Reachy's memory brief (use naturally, do not recite):"


def read_wake_brief() -> str | None:
    roots = _canonical_roots()
    root = roots.get("reachy") or next(iter(roots.values()), "")
    if not root or not os.path.isdir(root):
        return None
    p = os.path.join(root, "wake-brief.md")
    if os.path.islink(p):
        return None
    res = safe_read(p, root)
    if res is None:
        return None
    text = res[0]
    m = _FM.match(text)
    if m:
        text = text[m.end():]
    return text.strip()


def build_brief() -> dict:
    base = read_wake_brief()
    retracted = read_retracted()
    rq = retracted_matchers(retracted)
    if base and rq:
        base = "\n".join(l for l in base.splitlines() if not is_retracted_text(norm(l), rq))
    today = today_local()
    caps = [c for c in active_captures() if not is_retracted_text(norm(c.get("fact", "")), rq)
            and not c.get("exported")]
    caps.sort(key=lambda x: x.get("ts", ""))
    pinned = [x for x in caps if x.get("pin_to_brief")]
    others = [x for x in caps if not x.get("pin_to_brief")][-12:]
    lines = []
    for cap in pinned + others:
        day = (cap.get("ts") or "")[:10]
        tag = "today" if day == today else day
        lines.append("- (" + tag + ") " + cap.get("fact", "").strip())
    parts = [BRIEF_HEADER]
    if base:
        parts.append(base)
    if lines:
        parts.append("Recently remembered (not yet filed by the vault flusher):")
        parts.extend(lines)
    if not base and not lines:
        parts.append("(No saved memories yet.)")
    text = "\n".join(parts)
    truncated = False
    if len(text) > BRIEF_CAP:
        truncated = True
        cut = text[:BRIEF_CAP - 1]
        nl = cut.rfind("\n")
        text = (cut[:nl] if nl > BRIEF_CAP * 0.5 else cut).rstrip()
    return {"ok": True, "brief": text, "chars": len(text), "cap": BRIEF_CAP, "truncated": truncated,
            "wake_brief_present": base is not None, "pending_captures": len(lines),
            "generated_at": now_iso()}


# ---------------------------------------------------------------- background loop

_bg_stop = threading.Event()


def refresh_snapshot() -> dict:
    """Update the in-memory stats snapshot so /health never touches SQLite or Ollama."""
    try:
        st = stats()
        sessions = len(list(SESSIONS_DIR.glob("*.jsonl"))) if SESSIONS_DIR.exists() else 0
        _stats_snapshot.update({
            "files": st["files"],
            "chunks": st["chunks"],
            "embeddings": st["embeddings"],
            "links": st["links"],
            "fts5": st["fts5"],
            "last_index": st["last_index"],
            "pending_captures_active": len(active_captures()),
            "retractions": len(read_retracted().get("retractions", [])),
            "sessions_stored": sessions,
            "ollama_ready": _embed_status["ready"],
            "ollama_error": _embed_status["error"],
        })
    except Exception:  # noqa: BLE001
        pass
    return dict(_stats_snapshot)


def snapshot() -> dict:
    return dict(_stats_snapshot)


def background_loop() -> None:
    last_embed_try = 0.0
    while not _bg_stop.is_set():
        try:
            ollama_ready(max_age=30.0)
            reindex()
            if time.time() - last_embed_try > 20:
                last_embed_try = time.time()
                embed_missing()
            refresh_snapshot()
        except Exception as e:  # noqa: BLE001
            print(now_iso() + " background index error: " + type(e).__name__ + ": " + str(e), flush=True)
        _bg_stop.wait(INDEX_INTERVAL_S)


def start_background() -> threading.Thread:
    t = threading.Thread(target=background_loop, daemon=True, name="reachy-memory-indexer")
    t.start()
    return t


def stats() -> dict:
    c = db()
    files = {r["root"]: r["n"] for r in c.execute("SELECT root, COUNT(*) n FROM files GROUP BY root")}
    chunks = c.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    emb = c.execute("SELECT COUNT(*) FROM embeddings WHERE model=?", (EMBED_MODEL,)).fetchone()[0]
    links_n = c.execute("SELECT COUNT(*) FROM links WHERE dst_path IS NOT NULL").fetchone()[0]
    last = c.execute("SELECT v FROM meta WHERE k='last_index'").fetchone()
    try:
        c.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()
        fts = True
    except sqlite3.Error:
        fts = False
    return {"files": files, "chunks": chunks, "embeddings": emb, "links": links_n, "fts5": fts,
            "last_index": last[0] if last else None}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--reindex", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--embed", action="store_true")
    ap.add_argument("--search")
    ap.add_argument("--check-path")
    a = ap.parse_args()
    if a.check_path:
        print(json.dumps(check_path_allowed(a.check_path), indent=2))
    if a.reindex or a.force:
        print(json.dumps(reindex(force=a.force)))
    if a.embed:
        print("embedded", embed_missing())
    if a.search:
        print(json.dumps(search(a.search), indent=2, ensure_ascii=False))
    print(json.dumps(stats()))

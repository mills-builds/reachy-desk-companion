#!/usr/bin/env python3
"""sync_scope.py - Multi-robot selective replication under the Single-Writer Gatekeeper model.

Architecture:
  - One Gatekeeper / librarian (e.g. The Keeper) owns all canonical writes to the master vault.
  - Robots (Reachy, Microduck, living-room companions, etc.) are strictly read-only consumers
    of their replicated vault slice and submit append-only captures/intake back via HTTP.
  - Per-robot declarative allowlist manifests (JSON or TOML, stdlib only) control which folders
    and tags are replicated.
  - Out-of-scope [[wikilinks]] are redacted to [redacted-link] so restricted titles/paths never
    leak across robot boundaries.
  - Secret patterns are redacted before export, and retracted_ids.json tombstones are merged
    monotonically so forgotten items can never resurrect on sync or factory reset.
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import shutil
import tempfile
import uuid
try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import flush_to_vault as fv  # noqa: E402
import indexer as ix  # noqa: E402

ROBOT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
REDACTED_LINK_TOKEN = "[redacted-link]"
_LINE_FILTER_FILES = {"wake-brief.md", "facts.md"}


@dataclasses.dataclass(frozen=True)
class ScopeManifest:
    schema_version: int
    robot_id: str
    description: str
    writer_role: str
    gatekeeper: str
    allowed_folders: tuple[str, ...]
    allowed_tags: tuple[str, ...] = ()
    denied_tags: tuple[str, ...] = ()
    include_wake_brief: bool = True
    max_file_bytes: int = 2_000_000
    graph_hops: int = 2
    intake_endpoint: str = "/capture"

    def canonical_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "robot_id": self.robot_id,
            "description": self.description,
            "writer_role": self.writer_role,
            "gatekeeper": self.gatekeeper,
            "allowed_folders": list(self.allowed_folders),
            "allowed_tags": list(self.allowed_tags),
            "denied_tags": list(self.denied_tags),
            "include_wake_brief": self.include_wake_brief,
            "max_file_bytes": self.max_file_bytes,
            "graph_hops": self.graph_hops,
            "intake_endpoint": self.intake_endpoint,
        }

    def canonical_json(self) -> str:
        return json.dumps(self.canonical_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _validate_folder_entry(raw: str) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"allowed_folders entry must be string, got {type(raw).__name__}")
    name = raw.strip()
    if not name:
        raise ValueError("allowed_folders cannot contain empty entries")
    if name.startswith(("/", "~")) or (len(name) > 1 and name[1] == ":"):
        raise ValueError(f"allowed_folders entry must be relative: {raw!r}")
    name = name.replace("\\", "/").strip("/")
    parts = [p for p in Path(name).parts if p not in ("", ".")]
    if not parts or ".." in parts or Path(name).is_absolute():
        raise ValueError(f"invalid allowed_folders entry: {raw!r}")
    rel = "/".join(parts)
    if rel.lower() in ix.RESERVED_KEYS:
        raise ValueError(f"allowed_folders cannot use reserved key: {raw!r}")
    return rel


def parse_manifest(data: dict) -> ScopeManifest:
    if not isinstance(data, dict):
        raise ValueError("manifest must be a JSON/TOML object")
    version = data.get("schema_version")
    if version != 1:
        raise ValueError(f"unsupported manifest schema_version: {version!r} (expected 1)")
    robot_id = str(data.get("robot_id") or "").strip()
    if not ROBOT_ID_RE.match(robot_id):
        raise ValueError(f"invalid robot_id: {robot_id!r}")
    writer_role = str(data.get("writer_role") or "").strip()
    if writer_role != "read_only_consumer":
        raise ValueError(
            f"Single-Writer Gatekeeper violation: writer_role must be 'read_only_consumer', got {writer_role!r}"
        )
    gatekeeper = str(data.get("gatekeeper") or "").strip()
    if not gatekeeper:
        raise ValueError("manifest must declare a non-empty gatekeeper")
    raw_folders = data.get("allowed_folders")
    if not isinstance(raw_folders, list) or not raw_folders:
        raise ValueError("manifest allowed_folders must be a non-empty list")
    folders: list[str] = []
    seen_low: set[str] = set()
    for f in raw_folders:
        rel = _validate_folder_entry(f)
        if rel.lower() not in seen_low:
            seen_low.add(rel.lower())
            folders.append(rel)

    def _norm_tags(val) -> tuple[str, ...]:
        if val is None:
            return ()
        if not isinstance(val, list):
            raise ValueError("tag allowlist/denylist must be a list")
        return tuple(sorted({str(t).strip().lower() for t in val if str(t).strip()}))

    max_bytes = int(data.get("max_file_bytes", 2_000_000))
    max_bytes = max(1024, min(max_bytes, 10_000_000))
    hops = max(0, min(2, int(data.get("graph_hops", 2))))
    return ScopeManifest(
        schema_version=1,
        robot_id=robot_id,
        description=str(data.get("description") or "").strip(),
        writer_role=writer_role,
        gatekeeper=gatekeeper,
        allowed_folders=tuple(folders),
        allowed_tags=_norm_tags(data.get("allowed_tags")),
        denied_tags=_norm_tags(data.get("denied_tags")),
        include_wake_brief=bool(data.get("include_wake_brief", True)),
        max_file_bytes=max_bytes,
        graph_hops=hops,
        intake_endpoint=str(data.get("intake_endpoint") or "/capture").strip(),
    )


def load_manifest(path: Path) -> ScopeManifest:
    raw = path.read_bytes()
    if path.suffix.lower() == ".toml":
        try:
            import tomllib
        except ModuleNotFoundError as exc:
            raise RuntimeError("TOML manifests require Python 3.11+ (stdlib tomllib)") from exc
        data = tomllib.loads(raw.decode("utf-8"))
    else:
        data = json.loads(raw.decode("utf-8"))
    return parse_manifest(data)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
        ix._fsync_dir(path.parent)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class _ReplicaLock:
    """Advisory exclusive file lock serializing replica publication on POSIX hosts."""

    def __init__(self, lock_path: Path) -> None:
        self._path = lock_path
        self._fd: int | None = None

    def __enter__(self):
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._fd = os.open(str(self._path), os.O_CREAT | os.O_RDWR, 0o600)
        if fcntl is not None:
            fcntl.flock(self._fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *_exc):
        if self._fd is not None:
            try:
                if fcntl is not None:
                    fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None


def _atomic_symlink(link_path: Path, target: str) -> None:
    """Atomically create or update a symlink via a sibling temp symlink + os.replace + dir fsync."""
    tmp_link = link_path.parent / f".{link_path.name}.{uuid.uuid4().hex[:8]}.tmp"
    os.symlink(target, tmp_link)
    try:
        os.replace(tmp_link, link_path)
    except Exception:
        try:
            tmp_link.unlink()
        except OSError:
            pass
        raise
    ix._fsync_dir(link_path.parent)


def _read_retracted_file(path: Path) -> dict:
    """Read retracted_ids.json; returns empty only if absent, fails closed on corrupt/unreadable files."""
    if not path.exists():
        return {"ids": [], "queries": [], "retractions": []}
    raw = path.read_text(encoding="utf-8")
    d = json.loads(raw)
    if not isinstance(d, dict):
        raise ValueError(f"malformed retracted_ids.json (expected JSON object): {path}")
    raw_ids = d.get("ids", [])
    raw_queries = d.get("queries", [])
    raw_retractions = d.get("retractions", [])
    if not isinstance(raw_ids, list) or not all(isinstance(x, str) and x for x in raw_ids):
        raise ValueError(f"malformed 'ids' in retracted_ids.json: {path}")
    if not isinstance(raw_queries, list) or not all(isinstance(x, str) and x for x in raw_queries):
        raise ValueError(f"malformed 'queries' in retracted_ids.json: {path}")
    if not isinstance(raw_retractions, list) or not all(
        isinstance(x, dict) and isinstance(x.get("id"), str) and bool(x.get("id"))
        for x in raw_retractions
    ):
        raise ValueError(f"malformed 'retractions' in retracted_ids.json: {path}")
    return {
        "ids": list(raw_ids),
        "queries": list(raw_queries),
        "retractions": list(raw_retractions),
    }


def _merge_retracted(master_state_dir: Path | None, target_state_dir: Path) -> dict:
    """Monotonically union tombstones from master and target so forgotten items can never resurrect."""
    sources = []
    if master_state_dir is not None:
        sources.append(_read_retracted_file(master_state_dir / "retracted_ids.json"))
    sources.append(_read_retracted_file(target_state_dir / "retracted_ids.json"))

    ids = sorted({i for s in sources for i in s["ids"]})
    queries = sorted({q for s in sources for q in s["queries"]})
    ret_by_id: dict[str, dict] = {}
    for s in sources:
        for entry in s["retractions"]:
            rid = entry.get("id")
            if not isinstance(rid, str) or not rid:
                raise ValueError("malformed retraction entry missing non-empty string 'id'")
            ret_by_id[rid] = entry
    retractions = [ret_by_id[k] for k in sorted(ret_by_id)]
    return {"ids": ids, "queries": queries, "retractions": retractions}


def _iter_vault_folder_safe(master_vault: Path, folder_rel: str, max_file_bytes: int):
    """Yield (rel_inside_folder, text, mtime) using O_NOFOLLOW + canonical containment checks."""
    vault_real = os.path.realpath(str(master_vault))
    root_path = master_vault / folder_rel
    if root_path.is_symlink():
        return
    root_real = os.path.realpath(str(root_path))
    if not os.path.isdir(root_real) or not ix._under(root_real, vault_real):
        return
    stack = [root_real]
    while stack:
        d = stack.pop()
        try:
            entries = sorted(os.scandir(d), key=lambda e: e.name)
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
                    if ix._under(real, root_real):
                        stack.append(real)
                    continue
                if not e.is_file(follow_symlinks=False) or not e.name.endswith(".md"):
                    continue
                st = e.stat(follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode) or st.st_size > max_file_bytes:
                    continue
            except OSError:
                continue
            res = ix.safe_read(e.path, root_real)
            if res is not None:
                rel = os.path.relpath(e.path, root_real).replace(os.sep, "/")
                yield rel, res[0], res[1]


def _tag_permitted(tags: list[str], rel_name: str, manifest: ScopeManifest) -> bool:
    low_tags = {t.strip().lower() for t in tags if t.strip()}
    if manifest.denied_tags and (low_tags & set(manifest.denied_tags)):
        return False
    if manifest.allowed_tags:
        if low_tags & set(manifest.allowed_tags):
            return True
        if manifest.include_wake_brief and rel_name.lower() == "wake-brief.md":
            return True
        return False
    return True


def _build_permitted_link_keys(notes: list[dict]) -> set[str]:
    """Build the set of normalized target keys that resolve strictly within this robot's permitted slice."""
    keys: set[str] = set()
    for n in notes:
        rel_vault = n["rel_vault"]
        rel_folder = n["rel_folder"]
        root_key = n["root_key"]
        title = n["title"]

        for candidate in (rel_vault, rel_folder, f"{root_key}:{rel_folder}"):
            no_ext = candidate[:-3] if candidate.lower().endswith(".md") else candidate
            keys.add(no_ext.lower())
            nt = ix.norm(no_ext)
            if nt:
                keys.add(nt)
        stem = Path(rel_folder).stem
        keys.add(stem.lower())
        nstem = ix.norm(stem)
        if nstem:
            keys.add(nstem)
        ntitle = ix.norm(title)
        if ntitle:
            keys.add(ntitle)
    return keys


def _sanitize_wikilinks(text: str, permitted_keys: set[str]) -> tuple[str, int]:
    """Keep [[wikilinks]] that resolve inside the robot's permitted slice; redact all others."""
    redacted = 0

    def _replace(m: re.Match) -> str:
        nonlocal redacted
        bang = m.group(1)
        raw_target = m.group(2)
        target = ix.normalize_link_target(raw_target)
        # Preserve benign asset embeds (e.g. ![[diagram.png]]) only if they have no path traversal.
        if bang == "!" and not target:
            low = raw_target.strip().lower()
            if ".." not in raw_target.split("/") and any(low.endswith(ext) for ext in ix._ASSET_EXTS):
                return m.group(0)
        if target and (target.lower() in permitted_keys or ix.norm(target) in permitted_keys):
            return m.group(0)
        redacted += 1
        return REDACTED_LINK_TOKEN

    return ix._WIKI_LINK_ANY.sub(_replace, text), redacted


def _build_scoped_sqlite_index(db_path: Path, notes: list[dict], revision: str) -> dict:
    """Build a fresh, self-contained SQLite FTS5 + wikilink-graph index in DELETE mode inside staging."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    conn = sqlite3.connect(str(db_path), timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        # Use DELETE journal mode while building the immutable staged file so no -wal/-shm sidecars exist.
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA synchronous=FULL")
        conn.executescript(ix.SCHEMA)
        with conn:
            for n in notes:
                ix.index_file(conn, n["root_key"], n["rel_folder"], n["content"], n["mtime"], force=True)
            links_resolved = ix.resolve_links(conn)
            conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('last_index', ?)", (ix.now_iso(),))
            conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('schema_version', ?)", (ix.SCHEMA_VERSION,))
            conn.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('replica_revision', ?)", (revision,))
        chk = conn.execute("PRAGMA quick_check").fetchone()
        if not chk or chk[0] != "ok":
            raise sqlite3.DatabaseError("staged index quick_check failed")
        chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        files = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    finally:
        conn.close()
    ix._fsync_dir(db_path.parent)
    return {"files": files, "chunks": chunks, "links": links_resolved}


def _prune_stale_files(vault_out: Path, keep_relpaths: set[str]) -> int:
    removed = 0
    if not vault_out.exists():
        return 0
    for p in sorted(vault_out.rglob("*"), reverse=True):
        if p.is_file() or p.is_symlink():
            rel = p.relative_to(vault_out).as_posix()
            if rel not in keep_relpaths:
                p.unlink()
                removed += 1
        elif p.is_dir():
            try:
                p.rmdir()  # removes only if empty
            except OSError:
                pass
    return removed


def compute_revision(manifest: ScopeManifest, notes: list[dict], retracted: dict) -> str:
    """Deterministic SHA-256 revision over manifest + sorted exported files + canonical tombstones."""
    h = hashlib.sha256()
    h.update(manifest.canonical_json().encode("utf-8"))
    h.update(b"\n--FILES--\n")
    for n in sorted(notes, key=lambda x: x["rel_vault"]):
        h.update(n["rel_vault"].encode("utf-8"))
        h.update(b":")
        h.update(hashlib.sha256(n["content"].encode("utf-8")).hexdigest().encode("ascii"))
        h.update(b"\n")
    h.update(b"--TOMBSTONES--\n")
    tomb_canon = json.dumps(
        {"ids": sorted(retracted.get("ids", [])), "queries": sorted(retracted.get("queries", []))},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    h.update(tomb_canon.encode("utf-8"))
    return h.hexdigest()


def build_scoped_replica(
    master_vault: Path,
    manifest: ScopeManifest,
    output_dir: Path,
    master_state_dir: Path | None = None,
    build_index: bool = True,
) -> dict:
    """Build or update a deterministic, immutable-generation read-only replica for a single robot."""
    master_vault = master_vault.expanduser()
    output_dir = output_dir.expanduser()
    output_dir.mkdir(parents=True, exist_ok=True)

    # Acquire exclusive lock BEFORE reading tombstones or metadata so concurrent syncs cannot race.
    with _ReplicaLock(output_dir / ".sync.lock"):
        current_link = output_dir / "current"
        state_out = output_dir / "state"
        meta_path = output_dir / "replica_meta.json"

        retracted = _merge_retracted(master_state_dir, state_out)
        rq = ix.retracted_matchers(retracted)
        rids = [i for i in retracted.get("ids", []) if isinstance(i, str) and i]

        # Step 1: Collect allowlisted, tag-permitted, non-retracted notes.
        candidates: list[dict] = []
        retracted_suppressed = 0
        for folder_rel in manifest.allowed_folders:
            root_key = folder_rel.lower()
            for rel_folder, raw_text, mtime in _iter_vault_folder_safe(master_vault, folder_rel, manifest.max_file_bytes):
                fname = Path(rel_folder).name
                if not manifest.include_wake_brief and fname.lower() == "wake-brief.md":
                    continue
                title, tags, body = ix.parse_markdown(raw_text, Path(rel_folder).stem.replace("-", " "))
                if not _tag_permitted(tags, fname, manifest):
                    continue

                text = raw_text
                if rq or rids:
                    if fname.lower() in _LINE_FILTER_FILES:
                        kept_lines = []
                        dropped_any = False
                        for line in text.splitlines():
                            if ix.is_retracted_text(ix.norm(line), rq) or any(i in line for i in rids):
                                dropped_any = True
                                continue
                            kept_lines.append(line)
                        if dropped_any:
                            retracted_suppressed += 1
                        text = "\n".join(kept_lines).strip()
                        if not text:
                            continue
                    else:
                        prose_no_links = ix._WIKI_LINK_ANY.sub(" ", body)
                        blob = ix.norm(title + " " + prose_no_links)
                        if ix.is_retracted_text(blob, rq) or any(i in prose_no_links for i in rids):
                            retracted_suppressed += 1
                            continue

                rel_vault = f"{folder_rel}/{rel_folder}"
                candidates.append({
                    "root_key": root_key,
                    "folder_rel": folder_rel,
                    "rel_folder": rel_folder,
                    "rel_vault": rel_vault,
                    "title": title,
                    "tags": tags,
                    "raw_text": text,
                    "mtime": mtime,
                })

        # Step 2: Sanitize out-of-scope [[wikilinks]] and redact secrets.
        permitted_keys = _build_permitted_link_keys(candidates)
        exported: list[dict] = []
        redacted_links = 0
        redacted_secrets = 0
        for c in sorted(candidates, key=lambda x: x["rel_vault"]):
            sanitized, link_hits = _sanitize_wikilinks(c["raw_text"], permitted_keys)
            sanitized, secret_hits = fv.redact_secrets(sanitized)
            redacted_links += link_hits
            redacted_secrets += secret_hits
            exported.append({
                "root_key": c["root_key"],
                "rel_folder": c["rel_folder"],
                "rel_vault": c["rel_vault"],
                "title": c["title"],
                "mtime": c["mtime"],
                "content": sanitized,
            })

        # Step 3: Deterministic revision & index-revision fast path.
        revision = compute_revision(manifest, exported, retracted)
        prev_meta = None
        if meta_path.is_file():
            try:
                prev_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                prev_meta = None

        db_path = state_out / "index.sqlite"
        index_ready = (
            (not build_index and prev_meta is not None and prev_meta.get("index_revision") is None and not db_path.exists())
            or (
                build_index
                and prev_meta is not None
                and prev_meta.get("index_revision") == revision
                and prev_meta.get("index_schema_version") == ix.SCHEMA_VERSION
                and db_path.is_file()
            )
        )
        if (
            isinstance(prev_meta, dict)
            and prev_meta.get("revision") == revision
            and (state_out / "retracted_ids.json").is_file()
            and index_ready
        ):
            return {
                "ok": True,
                "robot_id": manifest.robot_id,
                "revision": revision,
                "unchanged": True,
                "file_count": len(exported),
                "redacted_links": redacted_links,
                "redacted_secrets": redacted_secrets,
                "retracted_suppressed": retracted_suppressed,
                "tombstone_count": len(retracted["ids"]) + len(retracted["queries"]),
                "output_dir": str(output_dir),
            }

        # Step 4: Build complete immutable generation in a unique staging directory.
        # Existing generations (and any live SQLite WAL/SHM handles open against them) are NEVER mutated.
        gens_root = output_dir / "generations"
        gens_root.mkdir(parents=True, exist_ok=True)
        gen_name = f"{revision[:16]}_{uuid.uuid4().hex[:8]}"
        stage_dir = Path(tempfile.mkdtemp(prefix=f".staging_{revision[:12]}_", dir=str(gens_root)))
        stage_vault = stage_dir / "vault"
        stage_state = stage_dir / "state"
        stage_vault.mkdir(parents=True, exist_ok=True)
        stage_state.mkdir(parents=True, exist_ok=True)

        try:
            for n in exported:
                _atomic_write_text(stage_vault / n["rel_vault"], n["content"])
            _atomic_write_text(
                stage_state / "retracted_ids.json",
                json.dumps(retracted, ensure_ascii=False, indent=2) + "\n",
            )
            index_stats = None
            if build_index:
                index_stats = _build_scoped_sqlite_index(stage_state / "index.sqlite", exported, revision)

            meta = {
                "schema_version": 1,
                "robot_id": manifest.robot_id,
                "writer_role": manifest.writer_role,
                "gatekeeper": manifest.gatekeeper,
                "allowed_folders": list(manifest.allowed_folders),
                "allowed_tags": list(manifest.allowed_tags),
                "denied_tags": list(manifest.denied_tags),
                "revision": revision,
                "generation": f"generations/{gen_name}",
                "index_revision": revision if build_index else None,
                "index_schema_version": ix.SCHEMA_VERSION if build_index else None,
                "file_count": len(exported),
                "redacted_links": redacted_links,
                "redacted_secrets": redacted_secrets,
                "retracted_suppressed": retracted_suppressed,
                "tombstone_count": len(retracted["ids"]) + len(retracted["queries"]),
                "index": index_stats,
                "built_at": ix.now_iso(),
            }
            _atomic_write_text(stage_dir / "replica_meta.json", json.dumps(meta, ensure_ascii=False, indent=2) + "\n")

            gen_dir = gens_root / gen_name
            os.replace(stage_dir, gen_dir)
            ix._fsync_dir(gens_root)
        except Exception:
            shutil.rmtree(stage_dir, ignore_errors=True)
            raise

        # Step 5: Publish atomically via a single current pointer swap.
        # Stable top-level symlinks (vault, state, replica_meta.json) delegate through current
        # so readers always see a 100% consistent snapshot of vault + tombstones + SQLite index + metadata.
        # Refuse to destroy pre-existing non-symlink paths (e.g. a legacy live state directory).
        for name, target in (("vault", "current/vault"), ("state", "current/state"), ("replica_meta.json", "current/replica_meta.json")):
            link = output_dir / name
            if link.exists() and not link.is_symlink():
                raise RuntimeError(
                    f"refusing to replace non-symlink path {link}; point sync_scope at a fresh generation output_dir"
                )
        _atomic_symlink(current_link, f"generations/{gen_name}")
        for name, target in (("vault", "current/vault"), ("state", "current/state"), ("replica_meta.json", "current/replica_meta.json")):
            link = output_dir / name
            if not (link.is_symlink() and os.readlink(link) == target):
                _atomic_symlink(link, target)

        return dict(meta, ok=True, unchanged=False, output_dir=str(output_dir))


def verify_replica_integrity(output_dir: Path, manifest: ScopeManifest) -> dict:
    """Verify a replica directory's metadata, tombstones, and revision hash match on-disk contents."""
    output_dir = output_dir.expanduser()
    meta_path = output_dir / "replica_meta.json"
    vault_out = output_dir / "vault"
    state_out = output_dir / "state"
    if not meta_path.is_file():
        return {"ok": False, "error": "replica_meta.json missing"}
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if meta.get("writer_role") != "read_only_consumer":
        return {"ok": False, "error": "invalid writer_role"}
    if not (state_out / "retracted_ids.json").is_file():
        return {"ok": False, "error": "retracted_ids.json missing"}
    retracted = _read_retracted_file(state_out / "retracted_ids.json")
    notes = []
    if vault_out.is_dir():
        for p in sorted(vault_out.rglob("*.md")):
            if p.is_symlink() or not p.is_file():
                continue
            rel = p.relative_to(vault_out).as_posix()
            notes.append({"rel_vault": rel, "content": p.read_text(encoding="utf-8")})
    actual_rev = compute_revision(manifest, notes, retracted)
    if actual_rev != meta.get("revision"):
        return {
            "ok": False,
            "error": "revision mismatch",
            "expected_revision": meta.get("revision"),
            "actual_revision": actual_rev,
            "file_count": len(notes),
        }

    # Verify SQLite index consistency when an index is expected.
    db_path = state_out / "index.sqlite"
    expected_idx_rev = meta.get("index_revision")
    if expected_idx_rev is not None:
        if expected_idx_rev != meta.get("revision"):
            return {"ok": False, "error": "index_revision does not match replica revision"}
        if not db_path.is_file():
            return {"ok": False, "error": "expected index.sqlite missing"}
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
            try:
                chk = conn.execute("PRAGMA quick_check").fetchone()
                if not chk or chk[0] != "ok":
                    return {"ok": False, "error": "index.sqlite quick_check failed"}
                rev_row = conn.execute("SELECT v FROM meta WHERE k='replica_revision'").fetchone()
                if not rev_row or rev_row[0] != expected_idx_rev:
                    return {"ok": False, "error": "index.sqlite replica_revision mismatch"}
                indexed_paths = {r[0] for r in conn.execute("SELECT path FROM files")}
            finally:
                conn.close()
        except sqlite3.Error as exc:
            return {"ok": False, "error": f"index.sqlite error: {exc}"}
        expected_paths = set()
        for n in notes:
            rel_vault = n["rel_vault"]
            matched_root = None
            for folder in manifest.allowed_folders:
                prefix = folder + "/"
                if rel_vault.startswith(prefix):
                    matched_root = (folder.lower(), rel_vault[len(prefix):])
                    break
            if matched_root is not None:
                expected_paths.add(matched_root[0] + ":" + matched_root[1])
        if indexed_paths != expected_paths:
            return {"ok": False, "error": "index.sqlite file set mismatch"}

    return {"ok": True, "expected_revision": meta.get("revision"), "actual_revision": actual_rev, "file_count": len(notes)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Build a scoped read-only vault replica for a robot (Single-Writer Gatekeeper).")
    ap.add_argument("--master-vault", required=True, help="Path to the Gatekeeper's master Markdown/Obsidian vault.")
    ap.add_argument("--manifest", required=True, help="Path to the robot's JSON or TOML allowlist manifest.")
    ap.add_argument("--output", required=True, help="Destination directory for the robot's scoped replica.")
    ap.add_argument("--master-state", default=None, help="Optional master state dir containing retracted_ids.json.")
    ap.add_argument("--no-index", action="store_true", help="Skip building the scoped SQLite index.")
    ap.add_argument("--verify", action="store_true", help="Verify replica integrity after syncing.")
    args = ap.parse_args(argv)

    manifest = load_manifest(Path(args.manifest))
    res = build_scoped_replica(
        master_vault=Path(args.master_vault),
        manifest=manifest,
        output_dir=Path(args.output),
        master_state_dir=Path(args.master_state) if args.master_state else None,
        build_index=not args.no_index,
    )
    if args.verify:
        res["verify"] = verify_replica_integrity(Path(args.output), manifest)
        if not res["verify"]["ok"]:
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 1
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

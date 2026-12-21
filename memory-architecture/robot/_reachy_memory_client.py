"""_reachy_memory_client.py - shared client for Reachy's memory tools and hooks.

Talks to the Mac memory service (launchd com.reachy.memory) at
http://127.0.0.1:8771 over the home network. If the Mac is asleep or
unreachable, writes are queued locally in
~/.local/share/reachy_mini_conversation_app/pending_sync/ and replayed on the
next wake or sleep. The leading underscore keeps this module from being loaded
as a tool by the external tools directory.

Standard library only (Python 3.12 on Reachy).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

SERVICE_URL = (os.environ.get("REACHY_MEMORY_URL") or os.environ.get("REACHY_MEMORY_SERVICE") or "http://127.0.0.1:8771").rstrip("/")
TOOL_TIMEOUT_S = float(os.environ.get("REACHY_MEMORY_TOOL_TIMEOUT_S", "1.5"))
BRIEF_TIMEOUT_S = float(os.environ.get("REACHY_MEMORY_BRIEF_TIMEOUT_S", "0.2"))
SYNC_TIMEOUT_S = 4.0

DATA_DIR = Path(os.environ.get(
    "REACHY_MEMORY_ROBOT_DIR",
    str(Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))) / "reachy_mini_conversation_app"),
))
PENDING_SYNC_DIR = DATA_DIR / "pending_sync"
SESSIONS_DIR = DATA_DIR / "sessions"
BRIEF_CACHE = DATA_DIR / "wake_brief_cache.md"

_sync_lock = threading.Lock()
_sync_rerun = threading.Event()


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _fsync_dir(path: Path) -> None:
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


def _ensure_dirs() -> None:
    PENDING_SYNC_DIR.mkdir(parents=True, exist_ok=True)
    SESSIONS_DIR.mkdir(parents=True, exist_ok=True)


def request(method: str, path: str, payload=None, timeout: float = TOOL_TIMEOUT_S):
    """Return (status, json) or raise OSError/URLError on network failure."""
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(SERVICE_URL + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, _parse_body(r.read())
    except urllib.error.HTTPError as e:
        body = _parse_body(e.read())
        if not body:
            body = {"ok": False, "error": "HTTP " + str(e.code)}
        return e.code, body


def _parse_body(raw: bytes) -> dict:
    """Decode a JSON object response; anything else (HTML error page, list, bad UTF-8) -> {}."""
    try:
        body = json.loads(raw.decode("utf-8") or "{}")
    except Exception:  # noqa: BLE001
        return {}
    return body if isinstance(body, dict) else {}


# ------------------------------------------------------------------ offline queue

def queue_offline(kind: str, payload: dict) -> str:
    _ensure_dirs()
    # Timestamp first so replay (sorted by file name) follows the order the owner asked,
    # e.g. "remember X" queued before "forget X" is replayed in that order.
    qid = dt.datetime.now().strftime("%Y%m%d%H%M%S%f") + "_" + kind + "_" + uuid.uuid4().hex[:6]
    rec = {"kind": kind, "queued_at": now_iso(), "payload": payload}
    tmp = PENDING_SYNC_DIR / (qid + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, PENDING_SYNC_DIR / (qid + ".json"))
    _fsync_dir(PENDING_SYNC_DIR)
    return qid


def _post_session_file(path: Path, timeout: float) -> bool:
    body = path.read_bytes()
    req = urllib.request.Request(SERVICE_URL + "/sessions", data=body, method="POST",
                                 headers={"Content-Type": "application/x-ndjson"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return 200 <= r.status < 300
    except urllib.error.HTTPError as e:
        # 400/413/422 mean the file will never be accepted; drop it rather than retry forever.
        # Other 4xx (403/404/408/429) can be transient or a misconfiguration: keep and retry.
        return e.code in (400, 413, 422)
    except (urllib.error.URLError, OSError, ValueError):
        return False


def sync_pending(timeout: float = SYNC_TIMEOUT_S) -> dict:
    """Replay queued captures/forgets and upload finished session files. Safe to call often."""
    stats = {"queued_sent": 0, "queued_left": 0, "sessions_sent": 0, "sessions_left": 0}
    if not _sync_lock.acquire(blocking=False):
        stats["busy"] = True
        _sync_rerun.set()  # the running sync does one more pass before it releases the lock
        return stats
    try:
        _sync_rerun.clear()
        _ensure_dirs()
        for p in sorted(PENDING_SYNC_DIR.glob("*.json")):
            try:
                rec = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                p.unlink(missing_ok=True)
                continue
            path = {"capture": "/capture", "forget": "/forget"}.get(rec.get("kind"))
            if path is None:
                p.unlink(missing_ok=True)
                continue
            payload = dict(rec.get("payload") or {})
            payload.setdefault("client_id", p.stem)
            try:
                status, _ = request("POST", path, payload, timeout=timeout)
            except (urllib.error.URLError, OSError):
                break  # Mac still unreachable
            if 200 <= status < 300:
                p.unlink(missing_ok=True)
                stats["queued_sent"] += 1
            elif status in (400, 413, 422):
                # Permanently rejected (e.g. refused secret): keep a copy for inspection, stop retrying.
                os.replace(p, p.with_suffix(".rejected"))
                stats["queued_rejected"] = stats.get("queued_rejected", 0) + 1
            else:
                break  # 403/404/408/429/5xx: keep queued and retry later
        stats["queued_left"] = len(list(PENDING_SYNC_DIR.glob("*.json")))
        for p in sorted(SESSIONS_DIR.glob("*.done.jsonl")):
            if _post_session_file(p, timeout):
                p.unlink(missing_ok=True)
                stats["sessions_sent"] += 1
            else:
                break
        stats["sessions_left"] = len(list(SESSIONS_DIR.glob("*.done.jsonl")))
        return stats
    finally:
        rerun = _sync_rerun.is_set()
        _sync_rerun.clear()
        _sync_lock.release()
        if rerun:
            sync_in_background()


def sync_in_background() -> None:
    threading.Thread(target=sync_pending, daemon=True, name="reachy-memory-sync").start()


# ------------------------------------------------------------------ transcript sink

_TOOL_NOISE = re.compile(r"Used tool |^\{.*\}$", re.S)


class TranscriptSink:
    """Appends final transcript turns to sessions/<session_id>.jsonl (one file per app run)."""

    def __init__(self) -> None:
        self.session_id = "reachy_" + dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:4]
        self.path = SESSIONS_DIR / (self.session_id + ".jsonl")
        self.started_at = now_iso()
        self._lock = threading.Lock()
        self._closed = False
        self.turns = 0

    def record(self, role: str, text: str) -> None:
        if not isinstance(text, str) or not text.strip():
            return
        try:
            _ensure_dirs()
            line = json.dumps({"ts": now_iso(), "role": role, "text": text}, ensure_ascii=False) + "\n"
            with self._lock:
                if self._closed:
                    return
                new = not self.path.exists()
                with open(self.path, "a", encoding="utf-8") as f:
                    if new:
                        f.write(json.dumps({"type": "session", "session_id": self.session_id,
                                            "started_at": self.started_at}) + "\n")
                    f.write(line)
                    f.flush()
                    os.fsync(f.fileno())
                self.turns += 1
        except OSError:
            pass

    def finish(self) -> None:
        """Mark this session complete (rename to *.done.jsonl) and upload in the background."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                if self.path.exists():
                    os.replace(self.path, SESSIONS_DIR / (self.session_id + ".done.jsonl"))
            except OSError:
                pass
        sync_in_background()


_sink = None
_sink_lock = threading.Lock()


def sink() -> TranscriptSink:
    global _sink
    with _sink_lock:
        if _sink is None or _sink._closed:
            _sink = TranscriptSink()
        return _sink


def recover_unfinished_sessions() -> int:
    """Atomically recover unfinished <id>.jsonl files left by a crash, dropping any truncated trailing line."""
    recovered = 0
    try:
        _ensure_dirs()
        for p in sorted(SESSIONS_DIR.glob("*.jsonl")):
            if p.name.endswith(".done.jsonl"):
                continue
            if _sink is not None and p == _sink.path:
                continue
            valid_lines: list[str] = []
            turn_count = 0
            try:
                # Split strictly on physical LF/CRLF bytes so Unicode line separators (U+2028/U+2029)
                # inside JSON strings are never split into corrupt fragments.
                raw_lines = [b.rstrip(b"\r").decode("utf-8", errors="replace") for b in p.read_bytes().split(b"\n")]
            except OSError:
                continue
            non_empty = [ln for ln in raw_lines if ln.strip()]
            corrupt_mid: list[str] = []
            for idx, raw in enumerate(non_empty):
                try:
                    obj = json.loads(raw)
                except json.JSONDecodeError:
                    if idx < len(non_empty) - 1:
                        corrupt_mid.append(raw)
                    continue  # drop truncated final line from power loss; quarantine mid-file corruption
                if not isinstance(obj, dict):
                    continue
                valid_lines.append(json.dumps(obj, ensure_ascii=False))
                if obj.get("type") != "session":
                    turn_count += 1
            if corrupt_mid:
                try:
                    p.with_name(p.stem + ".corrupt.jsonl").write_text("\n".join(corrupt_mid) + "\n", encoding="utf-8")
                except OSError:
                    pass
            if turn_count == 0:
                p.unlink(missing_ok=True)
                continue
            done_path = p.with_name(p.stem + ".done.jsonl")
            tmp_path = p.with_name(p.stem + "." + uuid.uuid4().hex[:8] + ".tmp")
            try:
                with open(tmp_path, "w", encoding="utf-8") as f:
                    f.write("\n".join(valid_lines) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, done_path)
                _fsync_dir(SESSIONS_DIR)
                p.unlink(missing_ok=True)
                _fsync_dir(SESSIONS_DIR)
                recovered += 1
            except OSError:
                tmp_path.unlink(missing_ok=True)
    except OSError:
        pass
    return recovered


# ------------------------------------------------------------------ wake brief

def fetch_brief(timeout: float = BRIEF_TIMEOUT_S):
    """Fetch Tier 1 brief with a short timeout; cache it. Fall back to the cached copy."""
    try:
        status, body = request("GET", "/brief", timeout=timeout)
        if status == 200 and isinstance(body.get("brief"), str) and body["brief"].strip():
            brief = body["brief"].strip()
            try:
                _ensure_dirs()
                tmp = BRIEF_CACHE.with_name(BRIEF_CACHE.name + "." + uuid.uuid4().hex[:8] + ".tmp")
                tmp.write_text(brief, encoding="utf-8")
                os.replace(tmp, BRIEF_CACHE)
            except OSError:
                pass
            return brief, "live"
    except (urllib.error.URLError, OSError, ValueError):
        pass
    try:
        cached = BRIEF_CACHE.read_text(encoding="utf-8").strip()
        if cached:
            return cached, "cache"
    except OSError:
        pass
    return "", "none"

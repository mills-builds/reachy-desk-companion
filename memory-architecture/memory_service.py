#!/usr/bin/env python3
"""memory_service.py - LAN memory service on the Mac for Reachy's three-tier memory.

Same pattern as the e-ink display service (com.reachy.eink-display): bound to the Mac's
LAN address plus localhost, port 8771, clients must be on the home network.

  GET  /health   status, index counts, FTS5/Ollama readiness, allowlisted roots
  GET  /brief    Tier 1 wake brief (<= 2400 chars): Reachy/wake-brief.md + active pending captures
  POST /recall   {"query","scope":"reachy"|"wiki"|"all","limit":3} -> compact snippets, latency, mode
  POST /capture  {"fact","category","pin_to_brief"} -> appended to pending_captures.jsonl, indexed now
  POST /forget   {"query"} or {"id"} -> suppresses matching captures, records retraction for the vault flusher
  POST /sessions completed Reachy session (JSON {"session_id","turns"} or raw JSONL) -> ~/.reachy-memory/sessions/
  GET  /allowlist/check?path=...  diagnostic for the allowlist security test (never returns file content)

Reads the vault only through indexer.py's allowlist. Never writes to ~/reachy-vault.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import json
import os
import re
import secrets
import signal
import socket
import sys
import tempfile
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import indexer as ix  # noqa: E402

PORT = int(os.environ.get("REACHY_MEMORY_PORT", "8771"))
BIND_SPEC = os.environ.get("REACHY_MEMORY_BIND", "auto").strip()
LOG_DIR = ix.STATE_DIR / "logs"
LOG_PATH = LOG_DIR / "memory_service.log"
MAX_BODY = 4_000_000
CATEGORIES = ("preference", "project", "person", "fact")
MAX_FACT_CHARS = 400
START = time.time()

# Same secret patterns as flush_to_vault.py (never store credentials in memory).
SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9]{20,}|xai-[A-Za-z0-9]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|github_pat_|AKIA[0-9A-Z]{16}|"
    r"AIza[0-9A-Za-z_-]{30,}|xox[abprs]-|-----BEGIN [A-Z ]*PRIVATE KEY|"
    r"(password|passwd|secret|api[_-]?key|token)\s*[:=]\s*\S{6,}|\b(?:[0-9][ -]?){13,19}\b)", re.I)
SENSITIVE_WORDS = re.compile(r"\b(password|passcode|pin code|credit card|card number|cvv|social security|ssn)\b", re.I)

_write_lock = threading.Lock()
_session_lock = threading.Lock()


def log(msg: str) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    line = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S") + " " + msg
    with open(LOG_PATH, "a") as f:
        f.write(line + "\n")
    print(line, flush=True)


def lan_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.1", 9))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def allowed(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_private or ip.is_loopback or ip.is_link_local


def resolve_bind_hosts(spec: str | None = None) -> list[str]:
    """Resolve bind addresses from REACHY_MEMORY_BIND ('127.0.0.1'/'loopback', 'auto', or CSV of private IPs)."""
    raw = (BIND_SPEC if spec is None else spec).strip().lower()
    if raw in ("127.0.0.1", "loopback", "localhost"):
        return ["127.0.0.1"]
    if not raw or raw == "auto":
        return list(dict.fromkeys([lan_ip(), "127.0.0.1"]))
    hosts: list[str] = []
    for part in raw.split(","):
        h = part.strip()
        if not h:
            continue
        if h == "localhost":
            h = "127.0.0.1"
        if allowed(h) and h not in hosts:
            hosts.append(h)
    return hosts or ["127.0.0.1"]


def new_id(prefix: str) -> str:
    return prefix + "_" + dt.datetime.now().strftime("%Y%m%d%H%M%S") + "_" + secrets.token_hex(3)


# ---------------------------------------------------------------- operations

def do_capture(body: dict) -> tuple[int, dict]:
    fact = body.get("fact")
    if not isinstance(fact, str) or not fact.strip():
        return 400, {"ok": False, "error": "fact must be a non-empty string"}
    fact = " ".join(fact.split())
    if len(fact) > MAX_FACT_CHARS:
        fact = fact[: MAX_FACT_CHARS - 3] + "..."
    if SECRET_RE.search(fact) or SENSITIVE_WORDS.search(fact):
        return 422, {"ok": False, "error": "refused: looks like a secret or sensitive detail; not stored",
                     "say": "I don't keep passwords or payment details in memory."}
    category = body.get("category", "fact")
    if category not in CATEGORIES:
        category = "fact"
    pin = bool(body.get("pin_to_brief", False))
    source = str(body.get("source", "reachy"))[:40]
    client_id = body.get("client_id")
    t0 = time.perf_counter()
    with _write_lock:
        for cap in ix.active_captures():
            if ix.norm(cap.get("fact", "")) == ix.norm(fact) or (client_id and cap.get("client_id") == client_id):
                return 200, {"ok": True, "id": cap["id"], "duplicate": True, "fact": cap.get("fact"),
                             "index_ms": 0.0, "latency_ms": round((time.perf_counter() - t0) * 1000, 1)}
        # Re-remembering something that was forgotten lifts the matching retraction queries,
        # otherwise the new capture would be stored but stay suppressed in recall and the brief.
        ret = ix.read_retracted()
        nf = ix.norm(fact)
        keep = [q for q in ret["queries"]
                if not (ix.norm(q) and (ix.norm(q) in nf or nf in ix.norm(q)
                                        or (ix.query_terms(q) and all(t in nf for t in ix.query_terms(q)))))]
        if len(keep) != len(ret["queries"]):
            ret["queries"] = keep
            ix.write_retracted(ret)
        cid = new_id("cap")
        rec = {"type": "capture", "id": cid, "ts": ix.now_iso(), "fact": fact, "category": category,
               "pin_to_brief": pin, "source": source, "status": "active"}
        if client_id:
            rec["client_id"] = str(client_id)[:80]
        ix.append_jsonl(ix.PENDING_PATH, rec)
        index_ms = ix.live_index_captures()
        ix.refresh_snapshot()
    log("capture " + cid + " category=" + category + " pin=" + str(pin))
    return 200, {"ok": True, "id": cid, "fact": fact, "category": category, "pin_to_brief": pin,
                 "index_ms": round(index_ms, 2),
                 "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                 "say": "Got it, I'll remember that."}


def do_forget(body: dict) -> tuple[int, dict]:
    query = body.get("query")
    fid = body.get("id")
    if not fid and (not isinstance(query, str) or not query.strip()):
        return 400, {"ok": False, "error": "forget requires 'query' or 'id'"}
    client_id = body.get("client_id")
    t0 = time.perf_counter()
    with _write_lock:
        ret = ix.read_retracted()
        if client_id:
            for prev in ret["retractions"]:
                if prev.get("client_id") == str(client_id)[:80]:
                    return 200, {"ok": True, "retraction_id": prev["id"], "removed": [], "duplicate": True,
                                 "queued_for_flush": True,
                                 "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                                 "say": "Okay, I'll forget that."}
        caps = ix.active_captures()
        if fid:
            matches = [c for c in caps if c["id"] == fid]
        else:
            nq = ix.norm(query)
            terms = [t for t in ix.query_terms(query)]
            matches = [c for c in caps if nq and nq in ix.norm(c.get("fact", ""))]
            if not matches and terms:
                matches = [c for c in caps if all(t in ix.norm(c.get("fact", "")) for t in terms)]
        rid = new_id("ret")
        removed = []
        for c in matches:
            ix.append_jsonl(ix.PENDING_PATH, {"type": "status", "id": c["id"], "status": "retracted", "ts": ix.now_iso()})
            if c["id"] not in ret["ids"]:
                ret["ids"].append(c["id"])
            removed.append({"id": c["id"], "fact": c.get("fact")})
        # Suppress by text too, so copies already written to the vault by the nightly flush
        # (facts.md, episodic notes) stop coming back from recall. Id-only forgets use the fact text.
        suppress = []
        if isinstance(query, str) and query.strip():
            suppress.append(" ".join(query.split())[:200])
        suppress += [" ".join(str(c.get("fact", "")).split())[:200] for c in matches if c.get("fact")]
        for q in suppress:
            if q and q not in ret["queries"]:
                ret["queries"].append(q)
        entry = {"id": rid, "ts": ix.now_iso(), "query": query if isinstance(query, str) else None,
                 "capture_ids": [c["id"] for c in matches], "exported": False, "queued_for_flush": True}
        if client_id:
            entry["client_id"] = str(client_id)[:80]
        ret["retractions"].append(entry)
        ix.write_retracted(ret)
        ix.live_index_captures()
        ix.refresh_snapshot()
    log("forget " + rid + " removed=" + str(len(removed)))
    return 200, {"ok": True, "retraction_id": rid, "removed": removed, "queued_for_flush": True,
                 "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                 "say": "Okay, I'll forget that." if removed or query else "Nothing matched."}


_SID_OK = re.compile(r"^[A-Za-z0-9._-]{1,80}$")


def do_sessions(raw: bytes, ctype: str) -> tuple[int, dict]:
    t0 = time.perf_counter()
    text = raw.decode("utf-8", "replace")
    turns: list[dict] = []
    sid = None
    meta: dict = {}
    stripped = text.strip()
    if not stripped:
        return 400, {"ok": False, "error": "empty session body"}
    obj = None
    try:
        obj = json.loads(stripped)  # a single JSON document: an envelope, or one JSONL record
    except json.JSONDecodeError:
        obj = None
    if isinstance(obj, dict) and isinstance(obj.get("turns"), list):
        sid = obj.get("session_id")
        turns = obj.get("turns") or []
        meta = {k: v for k, v in obj.items() if k != "turns"}
    else:
        records = []
        if obj is not None:
            records = [obj]
        else:
            for line in stripped.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    records.append(json.loads(line))
                except json.JSONDecodeError:
                    return 400, {"ok": False, "error": "invalid JSON/JSONL session body"}
        if not records or not all(isinstance(r, dict) for r in records):
            return 400, {"ok": False, "error": "session body must contain JSON objects"}
        for rec in records:
            if rec.get("type") == "session":
                if not sid:
                    sid = rec.get("session_id")
                meta.update(rec)
                continue
            if not sid and rec.get("session_id"):
                sid = rec.get("session_id")
            turns.append(rec)
    if not sid:
        sid = "sess_" + dt.datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + secrets.token_hex(2)
    sid = str(sid)
    if not _SID_OK.match(sid):
        return 400, {"ok": False, "error": "session_id may only contain letters, digits, dot, dash, underscore"}
    clean = []
    for t in turns:
        if not isinstance(t, dict):
            continue
        role = str(t.get("role", ""))[:20]
        txt = t.get("text", t.get("content", ""))
        if not isinstance(txt, str):
            txt = json.dumps(txt, ensure_ascii=False)
        clean.append({"ts": t.get("ts"), "role": role, "text": txt[:4000]})
    ix.ensure_state_dirs()
    path = ix.SESSIONS_DIR / (sid + ".jsonl")
    with _session_lock:
        fd, tmp_name = tempfile.mkstemp(prefix=sid + ".", suffix=".tmp", dir=str(ix.SESSIONS_DIR))
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "session", "session_id": sid, "received_at": ix.now_iso(),
                                "started_at": meta.get("started_at"), "ended_at": meta.get("ended_at"),
                                "turns": len(clean)}, ensure_ascii=False) + "\n")
            for t in clean:
                f.write(json.dumps(t, ensure_ascii=False) + "\n")
        os.replace(tmp_name, path)
    ix.refresh_snapshot()
    log("session " + sid + " turns=" + str(len(clean)))
    return 200, {"ok": True, "session_id": sid, "turns": len(clean), "stored": str(path),
                 "latency_ms": round((time.perf_counter() - t0) * 1000, 1)}


def do_health() -> dict:
    snap = ix.snapshot()
    return {"ok": True, "service": "reachy-memory", "version": 1,
            "uptime_s": round(time.time() - START),
            "index": {"files": snap["files"], "chunks": snap["chunks"], "embeddings": snap["embeddings"],
                      "links": snap.get("links", 0), "graph_hops_default": ix.GRAPH_HOPS_DEFAULT,
                      "fts5": snap["fts5"], "last_index": snap["last_index"]},
            "bind_mode": BIND_SPEC or "auto",
            "ollama": {"ready": snap["ollama_ready"], "model": ix.EMBED_MODEL, "cutoff_ms": int(ix.EMBED_CUTOFF_S * 1000),
                       "error": snap["ollama_error"]},
            "allowlist": ix.root_status(),
            "pending_captures_active": snap["pending_captures_active"],
            "retractions": snap["retractions"],
            "sessions_stored": snap["sessions_stored"],
            "state_dir": str(ix.STATE_DIR)}


# ---------------------------------------------------------------- HTTP

class _BodyError(ValueError):
    def __init__(self, code: int, msg: str) -> None:
        super().__init__(msg)
        self.code = code
        self.msg = msg


class FastHTTPServer(ThreadingHTTPServer):
    request_queue_size = 32
    allow_reuse_address = True
    daemon_threads = False
    block_on_close = True


class H(BaseHTTPRequestHandler):
    server_version = "ReachyMemory/1"

    def log_message(self, fmt, *args):  # quiet default logging
        pass

    def _send(self, code: int, obj: dict) -> None:
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _guard(self) -> bool:
        if not allowed(self.client_address[0]):
            self._send(403, {"ok": False, "error": "forbidden"})
            return False
        return True

    def _body(self) -> bytes:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise _BodyError(400, "invalid Content-Length")
        if n > MAX_BODY:
            raise _BodyError(413, "body too large")
        return self.rfile.read(n) if n else b""

    def do_GET(self):
        if not self._guard():
            return
        u = urlparse(self.path)
        t0 = time.perf_counter()
        try:
            if u.path == "/health":
                out = do_health()
            elif u.path == "/brief":
                out = ix.build_brief()
            elif u.path == "/allowlist/check":
                p = (parse_qs(u.query).get("path") or [""])[0]
                out = ix.check_path_allowed(p)
            else:
                self._send(404, {"ok": False, "error": "not found"})
                return
            out["server_ms"] = round((time.perf_counter() - t0) * 1000, 1)
            self._send(200, out)
        except Exception as e:  # noqa: BLE001
            log("GET " + u.path + " error: " + traceback.format_exc()[-800:])
            self._send(500, {"ok": False, "error": type(e).__name__})

    def do_POST(self):
        if not self._guard():
            return
        u = urlparse(self.path)
        try:
            raw = self._body()
            if u.path == "/sessions":
                code, out = do_sessions(raw, self.headers.get("Content-Type", ""))
            else:
                try:
                    body = json.loads(raw.decode("utf-8") or "{}")
                except json.JSONDecodeError:
                    self._send(400, {"ok": False, "error": "invalid JSON"})
                    return
                if not isinstance(body, dict):
                    self._send(400, {"ok": False, "error": "JSON object required"})
                    return
                if u.path == "/recall":
                    q = body.get("query")
                    if not isinstance(q, str) or not q.strip():
                        self._send(400, {"ok": False, "error": "query must be a non-empty string"})
                        return
                    out = ix.search(q.strip()[:500], str(body.get("scope", "all")), body.get("limit", 3),
                                    use_vectors=not bool(body.get("fts_only", False)),
                                    graph_hops=body.get("graph_hops"))
                    code = 200
                elif u.path == "/capture":
                    code, out = do_capture(body)
                elif u.path == "/forget":
                    code, out = do_forget(body)
                else:
                    self._send(404, {"ok": False, "error": "not found"})
                    return
            self._send(code, out)
        except _BodyError as e:
            self._send(e.code, {"ok": False, "error": e.msg})
        except Exception as e:  # noqa: BLE001
            log("POST " + u.path + " error: " + traceback.format_exc()[-800:])
            self._send(500, {"ok": False, "error": type(e).__name__})


def main() -> None:
    ix.ensure_state_dirs()
    ix.ollama_ready(max_age=0.0)
    st = ix.reindex()
    log("initial index: " + json.dumps(st))
    bg_thread = ix.start_background()
    hosts = resolve_bind_hosts()
    servers = []
    for host in hosts:
        try:
            servers.append(FastHTTPServer((host, PORT), H))
        except OSError as e:
            log("cannot bind " + host + ":" + str(PORT) + ": " + str(e))
    if not servers:
        sys.exit(1)

    shutdown_once = threading.Event()

    def _shutdown(signum, _frame):
        if shutdown_once.is_set():
            return
        shutdown_once.set()
        log("received signal " + str(signum) + "; shutting down cleanly")
        ix._bg_stop.set()
        for srv in servers:
            threading.Thread(target=srv.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _shutdown)
        except ValueError:
            pass

    log("memory service listening on " + ", ".join(s.server_address[0] for s in servers) + " port " + str(PORT))
    threads = []
    for s in servers[1:]:
        t = threading.Thread(target=s.serve_forever, daemon=True)
        t.start()
        threads.append(t)
    try:
        servers[0].serve_forever()
    finally:
        ix._bg_stop.set()
        for s in servers[1:]:
            try:
                s.shutdown()
            except Exception:
                pass
        for t in threads:
            t.join(timeout=5.0)
        bg_thread.join(timeout=5.0)
        for s in servers:
            try:
                s.server_close()
            except OSError:
                pass
        ix.checkpoint_wal()
        ix.close_thread_db()


if __name__ == "__main__":
    main()

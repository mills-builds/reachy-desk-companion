#!/usr/bin/env python3
"""bench_on_device.py - Stdlib-only on-device health & resource benchmark for Reachy's Pi.

Starts a live loopback (127.0.0.1) memory_service.py HTTP server over a realistic linked vault
and measures:
  - Resident memory (RSS) and Proportional Set Size (PSS) via /proc/<pid>/smaps_rollup & status
  - SQLite index + WAL + SHM disk footprint
  - Concurrent HTTP latency (p50, p95, p99, QPS) across worker threads for /health, /brief,
    and /recall (both flat graph_hops=0 and graph-aware graph_hops=2)

Usage:
  python3 memory-architecture/bench_on_device.py [--notes 80] [--workers 4] [--requests 200] [--json]
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import platform
import resource
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _percentile(samples: list[float], pct: float) -> float:
    if not samples:
        return 0.0
    s = sorted(samples)
    idx = min(len(s) - 1, max(0, int(round((pct / 100.0) * (len(s) - 1)))))
    return s[idx]


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _read_proc_memory_kb(pid: int) -> dict:
    """Read Linux RSS/PSS/VmHWM in KiB from /proc/<pid>/smaps_rollup and /proc/<pid>/status."""
    out: dict[str, float | None] = {"rss_kb": None, "pss_kb": None, "vm_hwm_kb": None, "source": "unavailable"}
    smaps = Path(f"/proc/{pid}/smaps_rollup")
    status = Path(f"/proc/{pid}/status")
    if smaps.is_file():
        try:
            for line in smaps.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("Rss:"):
                    out["rss_kb"] = float(line.split()[1])
                elif line.startswith("Pss:"):
                    out["pss_kb"] = float(line.split()[1])
            out["source"] = "proc_smaps_rollup"
        except OSError:
            pass
    if status.is_file():
        try:
            for line in status.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("VmRSS:") and out["rss_kb"] is None:
                    out["rss_kb"] = float(line.split()[1])
                    out["source"] = "proc_status"
                elif line.startswith("VmHWM:"):
                    out["vm_hwm_kb"] = float(line.split()[1])
        except OSError:
            pass
    if out["rss_kb"] is None and pid == os.getpid():
        ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        out["rss_kb"] = float(ru / 1024.0 if sys.platform == "darwin" else ru)
        out["source"] = "rusage"
    return out


def _sqlite_footprint_bytes(state_dir: Path) -> dict:
    db = state_dir / "index.sqlite"
    wal = state_dir / "index.sqlite-wal"
    shm = state_dir / "index.sqlite-shm"
    db_b = db.stat().st_size if db.exists() else 0
    wal_b = wal.stat().st_size if wal.exists() else 0
    shm_b = shm.stat().st_size if shm.exists() else 0
    return {
        "db_bytes": db_b,
        "wal_bytes": wal_b,
        "shm_bytes": shm_b,
        "total_bytes": db_b + wal_b + shm_b,
    }


def _generate_vault(vault: Path, num_notes: int) -> list[str]:
    reachy = vault / "Reachy"
    wiki = vault / "Wiki"
    reachy.mkdir(parents=True, exist_ok=True)
    wiki.mkdir(parents=True, exist_ok=True)

    (reachy / "wake-brief.md").write_text(
        "# Wake Brief\n- Owner builds desk robots and 3D-prints parts in PETG.\n"
        "- Active builds: Microduck walking robot and Reachy Mini desk companion.\n",
        encoding="utf-8",
    )
    (reachy / "facts.md").write_text(
        "# Facts\n- Prefers concise voice responses.\n- Uses 0.4 mm hardened steel nozzle for PETG.\n",
        encoding="utf-8",
    )

    topics = [
        ("microduck", "walking chassis servo calibration"),
        ("printer", "corexy petg extrusion nozzle temperature"),
        ("audio", "wake word microphone beamforming pipeline"),
        ("power", "lifepo4 regulator buck converter rail"),
        ("eink", "epaper spi display refresh waveform"),
        ("nfc", "pn532 i2c reader tag detection"),
        ("leds", "sk6812 rgbw status indicator level shifter"),
        ("network", "loopback service latency health telemetry"),
    ]
    for i in range(num_notes):
        tname, words = topics[i % len(topics)]
        nxt = (i + 1) % num_notes
        nxt2 = (i + 3) % num_notes
        body = (
            f"---\ntitle: Note {i:03d} {tname.title()}\ntags: [{tname}, benchmark]\n---\n"
            f"# Note {i:03d} {tname.title()}\n"
            f"Engineering log {i:03d} covering {words}.\n"
            f"Connected subsystem notes: [[note-{nxt:03d}]] and [[note-{nxt2:03d}]].\n"
            f"Measured nominal tolerance +/-0.05 mm at 24 C ambient.\n"
        )
        (wiki / f"note-{i:03d}.md").write_text(body, encoding="utf-8")

    return [
        "microduck chassis servo calibration",
        "petg extrusion nozzle temperature",
        "wake word microphone pipeline",
        "lifepo4 buck converter regulator",
        "pn532 i2c nfc tag reader",
        "sk6812 rgbw level shifter status",
    ]


def _http_json(url: str, payload: dict | None = None, timeout: float = 5.0) -> tuple[int, dict, float]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method="POST" if data is not None else "GET",
        headers={"Content-Type": "application/json"},
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = json.loads(r.read().decode("utf-8"))
        ms = (time.perf_counter() - t0) * 1000.0
        return r.status, body, ms


def run_benchmark(num_notes: int = 80, workers: int = 4, requests_per_mode: int = 160) -> dict:
    port = _pick_free_port()
    base_url = f"http://127.0.0.1:{port}"

    with tempfile.TemporaryDirectory(prefix="reachy_ondevice_bench_") as td:
        root = Path(td)
        vault = root / "vault"
        state = root / "state"
        queries = _generate_vault(vault, num_notes)

        env = dict(os.environ)
        env.update({
            "REACHY_MEMORY_VAULT": str(vault),
            "REACHY_MEMORY_STATE": str(state),
            "REACHY_MEMORY_FOLDERS": "Reachy,Wiki",
            "REACHY_MEMORY_BIND": "127.0.0.1",
            "REACHY_MEMORY_PORT": str(port),
            "REACHY_MEMORY_OLLAMA": "http://127.0.0.1:1",  # offline fast-fail for pure on-device benchmark
            "PYTHONDONTWRITEBYTECODE": "1",
        })

        proc = subprocess.Popen(
            [sys.executable, str(HERE / "memory_service.py")],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            # Wait for /health
            ready = False
            health = {}
            deadline = time.time() + 15.0
            while time.time() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(f"memory_service.py exited early with code {proc.returncode}")
                try:
                    code, health, _ = _http_json(base_url + "/health", timeout=1.0)
                    if code == 200 and health.get("ok"):
                        ready = True
                        break
                except Exception:
                    time.sleep(0.05)
            if not ready:
                raise RuntimeError("memory_service.py did not become healthy within 15s")

            mem_idle = _read_proc_memory_kb(proc.pid)
            fp_before = _sqlite_footprint_bytes(state)

            # Warm /brief & /health
            brief_ms: list[float] = []
            for _ in range(30):
                _, _, ms = _http_json(base_url + "/brief")
                brief_ms.append(ms)

            # Concurrent /recall benchmarks for graph_hops=0 and graph_hops=2
            recall_stats = {}
            for hops in (0, 2):
                latencies: list[float] = []
                errors = 0

                def _one(idx: int) -> float:
                    q = queries[idx % len(queries)]
                    code, body, ms = _http_json(
                        base_url + "/recall",
                        {"query": q, "scope": "all", "limit": 3, "fts_only": True, "graph_hops": hops},
                    )
                    if code != 200 or not body.get("ok"):
                        raise RuntimeError(f"recall failed: {code} {body}")
                    return ms

                t_wall0 = time.perf_counter()
                with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
                    futs = [ex.submit(_one, i) for i in range(requests_per_mode)]
                    for fut in concurrent.futures.as_completed(futs):
                        try:
                            latencies.append(fut.result())
                        except Exception:
                            errors += 1
                wall_s = max(1e-6, time.perf_counter() - t_wall0)
                recall_stats[f"hops_{hops}"] = {
                    "graph_hops": hops,
                    "requests": requests_per_mode,
                    "workers": workers,
                    "errors": errors,
                    "qps": round(len(latencies) / wall_s, 1),
                    "p50_ms": round(statistics.median(latencies), 2) if latencies else 0.0,
                    "p95_ms": round(_percentile(latencies, 95), 2) if latencies else 0.0,
                    "p99_ms": round(_percentile(latencies, 99), 2) if latencies else 0.0,
                }

            mem_loaded = _read_proc_memory_kb(proc.pid)
            fp_after = _sqlite_footprint_bytes(state)

            return {
                "platform": {
                    "system": platform.system(),
                    "machine": platform.machine(),
                    "python": platform.python_version(),
                },
                "service": {
                    "bind": f"127.0.0.1:{port}",
                    "notes": num_notes + 2,
                    "chunks": health.get("index", {}).get("chunks"),
                    "links": health.get("index", {}).get("links"),
                },
                "memory_kb": {
                    "idle": mem_idle,
                    "after_load": mem_loaded,
                },
                "sqlite_footprint_bytes": {
                    "before_load": fp_before,
                    "after_load": fp_after,
                },
                "brief_latency_ms": {
                    "p50_ms": round(statistics.median(brief_ms), 2),
                    "p95_ms": round(_percentile(brief_ms, 95), 2),
                },
                "concurrent_recall": recall_stats,
            }
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def main() -> int:
    ap = argparse.ArgumentParser(description="On-device resource and concurrent loopback benchmark for memory_service.py.")
    ap.add_argument("--notes", type=int, default=80, help="Synthetic wiki notes to index (default 80).")
    ap.add_argument("--workers", type=int, default=4, help="Concurrent HTTP client threads (default 4).")
    ap.add_argument("--requests", type=int, default=160, help="Requests per recall mode (default 160).")
    ap.add_argument("--json", action="store_true", help="Print JSON output.")
    ap.add_argument("--strict", action="store_true", help="Exit nonzero if any concurrent request fails.")
    args = ap.parse_args()

    report = run_benchmark(
        num_notes=max(10, args.notes),
        workers=max(1, args.workers),
        requests_per_mode=max(20, args.requests),
    )
    strict_fail = any(report['concurrent_recall'][k]['errors'] > 0 for k in ('hops_0', 'hops_2'))
    if args.json:
        print(json.dumps(report, indent=2))
        return 1 if (args.strict and strict_fail) else 0

    m = report["memory_kb"]["after_load"]
    fp = report["sqlite_footprint_bytes"]["after_load"]
    rss_mb = (m["rss_kb"] or 0.0) / 1024.0
    pss_mb = (m["pss_kb"] or 0.0) / 1024.0 if m["pss_kb"] is not None else None
    print(f"On-Device Loopback Benchmark ({report['platform']['system']} {report['platform']['machine']}, Python {report['platform']['python']})")
    print(f"Vault: {report['service']['notes']} notes, {report['service']['chunks']} chunks, {report['service']['links']} resolved links")
    pss_str = f"{pss_mb:.2f} MB" if pss_mb is not None else "n/a"
    print(f"Memory (after load): RSS={rss_mb:.2f} MB | PSS={pss_str} (source={m['source']})")
    print(
        f"SQLite footprint: DB={fp['db_bytes']/1024:.1f} KB, WAL={fp['wal_bytes']/1024:.1f} KB, "
        f"SHM={fp['shm_bytes']/1024:.1f} KB, Total={fp['total_bytes']/1024:.1f} KB"
    )
    print(f"GET /brief: p50={report['brief_latency_ms']['p50_ms']:.2f} ms, p95={report['brief_latency_ms']['p95_ms']:.2f} ms")
    for key, label in (("hops_0", "POST /recall (flat, 0-hop)"), ("hops_2", "POST /recall (graph, 2-hop)")):
        r = report["concurrent_recall"][key]
        print(
            f"{label:<28} workers={r['workers']} reqs={r['requests']} err={r['errors']} "
            f"p50={r['p50_ms']:.2f} ms p95={r['p95_ms']:.2f} ms qps={r['qps']:.1f}"
        )
    return 1 if (args.strict and strict_fail) else 0


if __name__ == "__main__":
    raise SystemExit(main())

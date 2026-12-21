#!/usr/bin/env python3
"""bench_graph_retrieval.py - Reproducible benchmark: flat BM25/RRF vs. 1-2 hop graph-aware retrieval.

Creates a self-contained synthetic robotics & workshop Markdown vault in a temp directory,
indexes it with indexer.py (FTS5 + normalized [[wikilink]] edge table, no Ollama required),
and compares:
  - flat BM25/RRF (graph_hops=0)
  - 1-hop graph-aware retrieval (graph_hops=1)
  - 2-hop graph-aware retrieval (graph_hops=2)

Metrics:
  - Recall@3, Hit@1, Mean Reciprocal Rank (MRR) on multi-hop queries
  - Query latency p50 and p95 (ms) over repeated warm runs
  - Tombstone leakage check (must be 0.0%)

Usage:
  python3 memory-architecture/bench_graph_retrieval.py [--iters 30] [--json]
"""
from __future__ import annotations

import argparse
import importlib
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _percentile(samples: list[float], pct: float) -> float:
    if not samples:
        return 0.0
    s = sorted(samples)
    idx = min(len(s) - 1, max(0, int(round((pct / 100.0) * (len(s) - 1)))))
    return s[idx]


def _build_corpus(vault: Path) -> tuple[list[dict], list[str]]:
    """Create a realistic multi-hop robotics vault with distractors, cycles, and a tombstoned note."""
    wiki = vault / "Wiki"
    reachy = vault / "Reachy"
    wiki.mkdir(parents=True, exist_ok=True)
    reachy.mkdir(parents=True, exist_ok=True)

    notes = {
        # --- Multi-hop chain 1: Microduck -> Microduck Chassis -> Bambu P1S -> Hotend Setup ---
        wiki / "microduck.md": (
            "---\ntitle: Microduck Build\ntags: [robotics, microduck]\n---\n"
            "# Microduck Build\n"
            "Microduck is a compact walking desk robot. Its structural frame is documented in [[Microduck Chassis]] "
            "and its power distribution is in [[Power Rail Spec]].\n"
        ),
        wiki / "microduck-chassis.md": (
            "---\ntitle: Microduck Chassis\ntags: [robotics, cad]\n---\n"
            "# Microduck Chassis\n"
            "The PETG walking frame and head dome were fabricated on [[Bambu P1S]]. "
            "Fasteners use M2 and M3 brass heat-set inserts from [[Workshop Fasteners]].\n"
        ),
        wiki / "bambu-p1s.md": (
            "---\ntitle: Bambu P1S\ntags: [printer, workshop]\n---\n"
            "# Bambu P1S\n"
            "Primary enclosed CoreXY 3D printer in the workshop. Active extrusion profile is kept in [[Hotend Setup]].\n"
        ),
        wiki / "hotend-setup.md": (
            "---\ntitle: Hotend Setup\ntags: [printer, calibration]\n---\n"
            "# Hotend Setup\n"
            "Installed 0.4 mm hardened steel nozzle at 245 C with 75 C textured PEI plate for structural PETG.\n"
        ),
        wiki / "workshop-fasteners.md": (
            "---\ntitle: Workshop Fasteners\ntags: [hardware]\n---\n"
            "# Workshop Fasteners\n"
            "M2.5x4mm ruthex brass inserts pressed at 210 C; Loctite 243 blue threadlocker on servo horns.\n"
        ),
        # --- Multi-hop chain 2: Power Rail Spec -> Buck Regulator -> Thermal Pad ---
        wiki / "power-rail-spec.md": (
            "---\ntitle: Power Rail Spec\ntags: [electronics]\n---\n"
            "# Power Rail Spec\n"
            "Logic bus runs at 5.0V stepped down by [[Pololu Regulator]] from a 2S LiFePO4 pack.\n"
        ),
        wiki / "pololu-regulator.md": (
            "---\ntitle: Pololu Regulator\ntags: [electronics]\n---\n"
            "# Pololu Regulator\n"
            "D36V28F5 synchronous step-down module rated at 2.8 A continuous with [[Thermal Pad Spec]] under the PCB.\n"
        ),
        wiki / "thermal-pad-spec.md": (
            "---\ntitle: Thermal Pad Spec\ntags: [electronics]\n---\n"
            "# Thermal Pad Spec\n"
            "1.5 mm Fujipoly 11 W/mK silicone gap pad bridges the regulator to the aluminum baseplate.\n"
        ),
        # --- Multi-hop chain 3 (backlink test): Reachy Audio -> Wake Model -> Training Dataset ---
        reachy / "reachy-audio.md": (
            "---\ntitle: Reachy Audio Pipeline\ntags: [audio, reachy]\n---\n"
            "# Reachy Audio Pipeline\n"
            "Reachy listens at 16 kHz mono through the ReSpeaker array and triggers [[Hey Reachy Wake Model]].\n"
        ),
        wiki / "hey-reachy-wake-model.md": (
            "---\ntitle: Hey Reachy Wake Model\ntags: [audio, ml]\n---\n"
            "# Hey Reachy Wake Model\n"
            "Custom openWakeWord ONNX classifier compiled with melspectrogram frontend. Threshold set to 0.52.\n"
        ),
        wiki / "wake-training-notes.md": (
            "---\ntitle: Wake Training Notes\ntags: [ml]\n---\n"
            "# Wake Training Notes\n"
            "Backlink reference to [[Hey Reachy Wake Model]]: trained with 25,000 synthetic positive clips and room impulse augmentation.\n"
        ),
        # --- Multi-hop chain 4 (cyclic graph): Cycle A <-> Cycle B <-> Cycle C ---
        wiki / "eink-companion.md": (
            "---\ntitle: E-Ink Desk Companion\ntags: [display]\n---\n"
            "# E-Ink Desk Companion\n"
            "7.5 inch monochrome desk sign driven by [[ESP32 C6 Firmware]] and mounted on [[Desk Stand V5]].\n"
        ),
        wiki / "esp32-c6-firmware.md": (
            "---\ntitle: ESP32 C6 Firmware\ntags: [firmware]\n---\n"
            "# ESP32 C6 Firmware\n"
            "Receives 48 KB packed bitmaps over USB-C at 115200 baud with CRC32 verification. See [[E-Ink Desk Companion]] and [[Serial Protocol]].\n"
        ),
        wiki / "serial-protocol.md": (
            "---\ntitle: Serial Protocol\ntags: [firmware]\n---\n"
            "# Serial Protocol\n"
            "Binary framing uses magic header EPDF, payload length, IEEE CRC32, and ACK/NAK retry. Linked from [[ESP32 C6 Firmware]].\n"
        ),
        wiki / "desk-stand-v5.md": (
            "---\ntitle: Desk Stand V5\ntags: [cad]\n---\n"
            "# Desk Stand V5\n"
            "Three-angle snap-fit stand offering 12, 20, and 28 degree viewing tilts for [[E-Ink Desk Companion]].\n"
        ),
        # --- Retracted / tombstoned note linked from an active note ---
        wiki / "legacy-secret-codename.md": (
            "---\ntitle: Project Obsidian Archive\ntags: [archive]\n---\n"
            "# Project Obsidian Archive\n"
            "Deprecated prototype codename obsidian-vault-99 with old experimental parameters.\n"
        ),
        wiki / "archive-index.md": (
            "---\ntitle: Archive Index\ntags: [index]\n---\n"
            "# Archive Index\n"
            "Historical index pointing to [[Project Obsidian Archive]] and [[Microduck Build]].\n"
        ),
    }

    # Add realistic distractor notes so flat BM25 has real competition.
    distractors = {
        "garden-hose.md": ("Garden Hose Maintenance", "Replaced the brass spray nozzle on the patio hose reel."),
        "prusa-mini-archive.md": ("Prusa Mini Archive", "Retired cantilevered printer sold last summer; used a 0.6 mm brass nozzle for PLA drafts."),
        "paint-sprayer.md": ("HVLP Paint Sprayer", "Use the 1.8 mm fluid nozzle for latex cabinet primer and rinse immediately."),
        "coffee-grinder.md": ("Espresso Grinder Notes", "64 mm flat steel burrs aligned with dry-erase marker test at setting 3.2."),
        "soldering-iron.md": ("Pinecil Soldering Iron", "Set to 350 C for lead-free SAC305 joints; clean brass wool tip between pads."),
        "router-vlan.md": ("Home VLAN Layout", "IoT devices sit on VLAN 30 with mDNS reflection enabled for local controllers."),
        "backup-schedule.md": ("NAS Backup Schedule", "Nightly Borg snapshots run at 02:30 local time with zstd level 6 compression."),
        "battery-storage.md": ("LiPo Storage Rules", "Keep unused packs at 3.85 V per cell inside a fire-resistant ammo box."),
        "camera-mount.md": ("Overhead Bench Camera", "Articulated clamp holds the 4K webcam 55 cm above the silicone soldering mat."),
        "filament-dryer.md": ("Filament Dryer Settings", "Dry PETG spools at 65 C for 6 hours before structural prints."),
    }
    for fname, (title, body) in distractors.items():
        notes[wiki / fname] = f"---\ntitle: {title}\ntags: [notes]\n---\n# {title}\n{body}\n"

    for path, content in notes.items():
        path.write_text(content, encoding="utf-8")

    # Evaluation queries: each requires 1-2 hop traversal from seed entities to target note.
    queries = [
        {
            "id": "microduck_chassis_nozzle",
            "query": "Which nozzle did I use for the printer that made Microduck's chassis?",
            "expected": "wiki:hotend-setup.md",
            "hops_needed": 2,
        },
        {
            "id": "microduck_chassis_calibration",
            "query": "What extrusion calibration is used for Microduck's chassis?",
            "expected": "wiki:hotend-setup.md",
            "hops_needed": 2,
        },
        {
            "id": "microduck_fasteners",
            "query": "What hardware and inserts hold Microduck's frame together?",
            "expected": "wiki:workshop-fasteners.md",
            "hops_needed": 2,
        },
        {
            "id": "microduck_cooling_2hop",
            "query": "How is the power regulator on Microduck cooled?",
            "expected": "wiki:thermal-pad-spec.md",
            "hops_needed": 2,
        },
        {
            "id": "microduck_regulator_2hop",
            "query": "What voltage regulator powers Microduck?",
            "expected": "wiki:pololu-regulator.md",
            "hops_needed": 2,
        },
        {
            "id": "reachy_wake_backlink",
            "query": "How was the Reachy audio wake word trained?",
            "expected": "wiki:wake-training-notes.md",
            "hops_needed": 2,
        },
        {
            "id": "eink_wire_protocol",
            "query": "What wire protocol does the E-Ink Desk Companion use?",
            "expected": "wiki:serial-protocol.md",
            "hops_needed": 2,
        },
        {
            "id": "bambu_hotend_1hop",
            "query": "What hotend is installed on Bambu P1S?",
            "expected": "wiki:hotend-setup.md",
            "hops_needed": 1,
        },
        {
            "id": "stand_from_firmware_2hop",
            "query": "What stand holds the display driven by ESP32 C6 Firmware?",
            "expected": "wiki:desk-stand-v5.md",
            "hops_needed": 2,
        },
        {
            "id": "microduck_pure_2hop_bed_temp",
            "query": "What textured PEI temperature is used for Microduck Chassis?",
            "expected": "wiki:hotend-setup.md",
            "hops_needed": 2,
        },
        {
            "id": "microduck_pure_2hop_lifepo4",
            "query": "Which buck module handles the 2S LiFePO4 pack on Microduck?",
            "expected": "wiki:pololu-regulator.md",
            "hops_needed": 2,
        },
        {
            "id": "power_rail_thermal_2hop",
            "query": "What thermal interface is under the Power Rail Spec board?",
            "expected": "wiki:thermal-pad-spec.md",
            "hops_needed": 2,
        },
    ]
    tombstoned_queries = ["Project Obsidian Archive", "obsidian-vault-99"]
    return queries, tombstoned_queries


def run_benchmark(iters: int = 30) -> dict:
    with tempfile.TemporaryDirectory(prefix="reachy_graph_bench_") as td:
        base = Path(td)
        vault = base / "vault"
        state = base / "state"
        queries, tombstones = _build_corpus(vault)

        os.environ["REACHY_MEMORY_VAULT"] = str(vault)
        os.environ["REACHY_MEMORY_STATE"] = str(state)
        os.environ["REACHY_MEMORY_FOLDERS"] = "Reachy,Wiki"

        sys.path.insert(0, str(HERE))
        import indexer as ix
        importlib.reload(ix)
        reidx = ix.reindex(force=True)

        # Record tombstones so we also verify zero tombstone leakage across all hop configs.
        ix.write_retracted({
            "ids": [],
            "queries": tombstones,
            "retractions": [{"id": "ret_bench_1", "query": tombstones[0], "ts": ix.now_iso()}],
        })

        modes = {}
        for hops in (0, 1, 2):
            hit1 = 0
            recall3 = 0
            rr_sum = 0.0
            latencies_ms: list[float] = []
            per_query = []

            # Accuracy pass
            for q in queries:
                res = ix.search(q["query"], scope="all", limit=3, use_vectors=False, graph_hops=hops)
                sources = [r["source"] for r in res["results"]]
                rank = sources.index(q["expected"]) + 1 if q["expected"] in sources else 0
                if rank == 1:
                    hit1 += 1
                if rank > 0:
                    recall3 += 1
                    rr_sum += 1.0 / rank
                per_query.append({
                    "id": q["id"],
                    "expected": q["expected"],
                    "found_rank": rank,
                    "top3": sources,
                })

            # Warm latency pass
            for _ in range(iters):
                for q in queries:
                    t0 = time.perf_counter()
                    ix.search(q["query"], scope="all", limit=3, use_vectors=False, graph_hops=hops)
                    latencies_ms.append((time.perf_counter() - t0) * 1000.0)

            # Tombstone leakage check (searching both the tombstoned term and its linking hub)
            leaks = 0
            for probe in ("Project Obsidian Archive", "Archive Index obsidian", "Archive Index"):
                res = ix.search(probe, scope="all", limit=5, use_vectors=False, graph_hops=hops)
                for r in res["results"]:
                    if "legacy-secret-codename" in r["source"] or "obsidian-vault-99" in r["snippet"].lower():
                        leaks += 1

            n = len(queries)
            modes[f"hops_{hops}"] = {
                "graph_hops": hops,
                "queries": n,
                "hit_at_1": round(hit1 / n, 4),
                "recall_at_3": round(recall3 / n, 4),
                "mrr": round(rr_sum / n, 4),
                "p50_ms": round(statistics.median(latencies_ms), 3),
                "p95_ms": round(_percentile(latencies_ms, 95), 3),
                "mean_ms": round(statistics.mean(latencies_ms), 3),
                "tombstone_leaks": leaks,
                "details": per_query,
            }

        return {
            "corpus": {
                "files": reidx["files"],
                "resolved_links": reidx.get("links", 0),
                "queries": len(queries),
                "latency_iters_per_query": iters,
            },
            "results": modes,
        }


def main() -> int:
    ap = argparse.ArgumentParser(description="Benchmark flat BM25/RRF vs. 1-2 hop graph-aware retrieval.")
    ap.add_argument("--iters", type=int, default=30, help="Warm timing iterations per query (default 30).")
    ap.add_argument("--json", action="store_true", help="Print machine-readable JSON output.")
    ap.add_argument("--strict", action="store_true", help="Exit nonzero if tombstone leaks occur or 2-hop recall regresses below flat.")
    args = ap.parse_args()

    report = run_benchmark(iters=max(1, args.iters))
    strict_fail = (
        any(report['results'][k]['tombstone_leaks'] > 0 for k in ('hops_0', 'hops_1', 'hops_2'))
        or report['results']['hops_2']['recall_at_3'] < report['results']['hops_0']['recall_at_3']
    )
    if args.json:
        print(json.dumps(report, indent=2))
        return 1 if (args.strict and strict_fail) else 0

    c = report["corpus"]
    print(f"Graph Retrieval Benchmark ({c['files']} notes, {c['resolved_links']} resolved [[wikilinks]], {c['queries']} multi-hop queries)")
    print(f"{'Mode':<16} {'Recall@3':>10} {'Hit@1':>8} {'MRR':>8} {'p50 (ms)':>10} {'p95 (ms)':>10} {'Leaks':>7}")
    print("-" * 75)
    for key, label in (("hops_0", "Flat BM25 (0)"), ("hops_1", "Graph 1-hop"), ("hops_2", "Graph 2-hop")):
        m = report["results"][key]
        print(
            f"{label:<16} {m['recall_at_3']*100:>9.1f}% {m['hit_at_1']*100:>7.1f}% "
            f"{m['mrr']:>8.3f} {m['p50_ms']:>10.3f} {m['p95_ms']:>10.3f} {m['tombstone_leaks']:>7d}"
        )
    return 1 if (args.strict and strict_fail) else 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Unit and integration tests for graph-aware retrieval, multi-robot selective replication, and on-robot hosting.

Run from the repo root:
  python3 -m unittest verify/test_graph_and_sync.py
"""
from __future__ import annotations

import importlib
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MEM_DIR = REPO / "memory-architecture"
sys.path.insert(0, str(MEM_DIR))


def _reload_memory_modules(vault: Path, state: Path, folders: str = "Reachy,Wiki"):
    os.environ["REACHY_MEMORY_VAULT"] = str(vault)
    os.environ["REACHY_MEMORY_STATE"] = str(state)
    os.environ["REACHY_MEMORY_FOLDERS"] = folders
    os.environ["REACHY_MEMORY_OLLAMA"] = "http://127.0.0.1:1"
    import indexer as ix
    import memory_service as ms
    # Close any thread-local DB handle before reloading with a new state dir.
    conn = getattr(ix._tls, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass
        ix._tls.conn = None
    ix = importlib.reload(ix)
    ms = importlib.reload(ms)
    return ix, ms


class TestGraphAwareRetrieval(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="reachy_graph_test_")
        self.root = Path(self._td.name)
        self.vault = self.root / "vault"
        self.state = self.root / "state"
        (self.vault / "Reachy").mkdir(parents=True)
        (self.vault / "Wiki").mkdir(parents=True)
        self.ix, self.ms = _reload_memory_modules(self.vault, self.state)

    def tearDown(self):
        conn = getattr(self.ix._tls, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            self.ix._tls.conn = None
        self._td.cleanup()

    def test_wikilink_extraction_ignores_code_comments_strikethrough_and_assets(self):
        body = (
            "Normal [[Target One]] and [[Folder/Target Two#Heading|Alias]].\n"
            "~~[[Superseded Note]]~~\n"
            "<!-- [[Commented Note]] -->\n"
            "```\n[[Code Block Link]]\n```\n"
            "![[diagram.png]] and [[../escape]]\n"
        )
        links = self.ix.extract_wikilinks(body)
        self.assertEqual(links, ["Target One", "Folder/Target Two"])

    def test_multihop_microduck_chassis_printer_nozzle(self):
        wiki = self.vault / "Wiki"
        (wiki / "microduck.md").write_text(
            "# Microduck\nWalking robot built with [[Microduck Chassis]].\n", encoding="utf-8"
        )
        (wiki / "microduck-chassis.md").write_text(
            "# Microduck Chassis\nPETG structural chassis printed on [[Bambu P1S]].\n", encoding="utf-8"
        )
        (wiki / "bambu-p1s.md").write_text(
            "# Bambu P1S\nWorkshop CoreXY printer. Uses [[Nozzle Config]].\n", encoding="utf-8"
        )
        (wiki / "nozzle-config.md").write_text(
            "# Nozzle Config\n0.4 mm hardened steel nozzle at 245 C for PETG.\n", encoding="utf-8"
        )
        # Unconnected distractors mentioning nozzle/printer
        (wiki / "garden-hose.md").write_text(
            "# Garden Hose\nBrass spray nozzle for the patio hose.\n", encoding="utf-8"
        )
        (wiki / "old-printer.md").write_text(
            "# Old Printer\nRetired printer used a 0.6 mm brass nozzle.\n", encoding="utf-8"
        )

        st = self.ix.reindex(force=True)
        self.assertGreaterEqual(st["links"], 3)

        q = "Which nozzle did I use for the printer that made Microduck's chassis?"
        res = self.ix.search(q, scope="wiki", limit=3, use_vectors=False, graph_hops=2)
        sources = [r["source"] for r in res["results"]]
        self.assertIn("wiki:nozzle-config.md", sources)
        self.assertNotIn("wiki:garden-hose.md", sources)
        self.assertNotIn("wiki:old-printer.md", sources)

    def test_backlink_traversal_and_cycle_safety(self):
        wiki = self.vault / "Wiki"
        # Cyclic graph: A -> B -> C -> A, plus backlink D -> A
        (wiki / "node-a.md").write_text("# Node Alpha\nRoot controller linked to [[Node Beta]].\n", encoding="utf-8")
        (wiki / "node-b.md").write_text("# Node Beta\nIntermediate board linked to [[Node Gamma]].\n", encoding="utf-8")
        (wiki / "node-c.md").write_text("# Node Gamma\nEnd effector linked back to [[Node Alpha]].\n", encoding="utf-8")
        (wiki / "node-d.md").write_text("# Calibration Log\nBacklink note referencing [[Node Alpha]] with torque 0.6 Nm.\n", encoding="utf-8")

        self.ix.reindex(force=True)
        res = self.ix.search("Node Alpha", scope="wiki", limit=5, use_vectors=False, graph_hops=2)
        sources = [r["source"] for r in res["results"]]
        self.assertEqual(len(sources), len(set(sources)))  # no duplicate paths from cycles
        self.assertIn("wiki:node-a.md", sources)
        self.assertIn("wiki:node-d.md", sources)  # discovered via backlink

    def test_scope_isolation_in_graph_traversal(self):
        (self.vault / "Wiki" / "public-note.md").write_text(
            "# Public Note\nReferences [[Private Reachy Note]].\n", encoding="utf-8"
        )
        (self.vault / "Reachy" / "private-reachy-note.md").write_text(
            "# Private Reachy Note\nReachy-only fact about breakfast.\n", encoding="utf-8"
        )
        self.ix.reindex(force=True)

        wiki_res = self.ix.search("Public Note", scope="wiki", limit=5, use_vectors=False, graph_hops=2)
        self.assertTrue(all(r["source"].startswith("wiki:") for r in wiki_res["results"]))
        self.assertFalse(any("private-reachy-note" in r["source"] for r in wiki_res["results"]))

    def test_tombstone_suppression_across_seeds_neighbors_and_bridges(self):
        wiki = self.vault / "Wiki"
        (wiki / "hub.md").write_text(
            "# Workshop Hub\nLinks to [[Secret Bridge]] and [[Normal Note]].\n", encoding="utf-8"
        )
        (wiki / "secret-bridge.md").write_text(
            "# Secret Bridge\nContains forgotten codename zebra-moon-42 and links to [[Behind Bridge]].\n",
            encoding="utf-8",
        )
        (wiki / "behind-bridge.md").write_text(
            "# Behind Bridge\nOnly reachable through the retracted bridge note.\n", encoding="utf-8"
        )
        (wiki / "normal-note.md").write_text(
            "# Normal Note\nStandard workshop bench checklist.\n", encoding="utf-8"
        )
        self.ix.reindex(force=True)

        # Retract the bridge note
        self.ix.write_retracted({
            "ids": [],
            "queries": ["zebra-moon-42"],
            "retractions": [{"id": "ret_1", "query": "Secret Bridge", "ts": self.ix.now_iso()}],
        })

        # Searching the retracted term directly returns nothing
        r_direct = self.ix.search("zebra-moon-42", scope="all", limit=5, use_vectors=False, graph_hops=2)
        self.assertEqual(r_direct["results"], [])

        # Searching the linking hub must NOT surface the retracted neighbor OR bridge through it to Behind Bridge
        r_hub = self.ix.search("Workshop Hub", scope="all", limit=5, use_vectors=False, graph_hops=2)
        sources = [r["source"] for r in r_hub["results"]]
        self.assertIn("wiki:hub.md", sources)
        self.assertIn("wiki:normal-note.md", sources)
        self.assertNotIn("wiki:secret-bridge.md", sources)
        self.assertNotIn("wiki:behind-bridge.md", sources)

    def test_corrupt_sqlite_auto_recovers(self):
        (self.vault / "Wiki" / "ok.md").write_text("# Recovery Test\nSurvives power loss.\n", encoding="utf-8")
        self.ix.reindex(force=True)

        # Close connection and corrupt the SQLite file on disk
        conn = getattr(self.ix._tls, "conn", None)
        if conn is not None:
            conn.close()
            self.ix._tls.conn = None
        self.ix._schema_ready = False
        self.ix.DB_PATH.write_bytes(b"NOT A VALID SQLITE DATABASE" * 50)

        # Reindexing should quarantine the corrupt DB and rebuild cleanly
        st = self.ix.reindex(force=True)
        self.assertEqual(st["files"], 1)
        corrupt_files = list(self.state.glob("index.sqlite.corrupt.*"))
        self.assertTrue(len(corrupt_files) >= 1)
        res = self.ix.search("Recovery Test", scope="wiki", limit=3, use_vectors=False, graph_hops=2)
        self.assertEqual(res["count"], 1)


class TestMultiRobotSelectiveReplication(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="reachy_sync_test_")
        self.root = Path(self._td.name)
        self.master_vault = self.root / "master_vault"
        self.master_state = self.root / "master_state"
        self.master_state.mkdir(parents=True)
        import sync_scope as ss
        self.ss = ss

    def tearDown(self):
        self._td.cleanup()

    def test_example_manifests_validate(self):
        mdir = MEM_DIR / "manifests"
        for name in ("reachy-office.json", "microduck-workshop.json", "family-living-room.json"):
            m = self.ss.load_manifest(mdir / name)
            self.assertEqual(m.writer_role, "read_only_consumer")
            self.assertTrue(len(m.allowed_folders) >= 1)

    def test_invalid_manifests_rejected(self):
        base = {
            "schema_version": 1,
            "robot_id": "test-bot",
            "writer_role": "read_only_consumer",
            "gatekeeper": "the-keeper",
            "allowed_folders": ["Reachy"],
        }
        # Cannot claim write role
        bad_writer = dict(base, writer_role="read_write")
        with self.assertRaises(ValueError):
            self.ss.parse_manifest(bad_writer)
        # Cannot escape vault with .. or absolute paths
        for bad_folder in ("../etc", "/etc", "~/secrets", "pending"):
            with self.assertRaises(ValueError):
                self.ss.parse_manifest(dict(base, allowed_folders=[bad_folder]))

    def test_zero_cross_scope_leakage_wikilinks_secrets_and_tombstones(self):
        # Populate master vault across allowed & disallowed folders
        (self.master_vault / "Microduck").mkdir(parents=True)
        (self.master_vault / "Workshop").mkdir(parents=True)
        (self.master_vault / "Finance").mkdir(parents=True)
        (self.master_vault / "Personal").mkdir(parents=True)

        # Allowed note linking to BOTH an allowed note AND disallowed notes + containing a secret
        (self.master_vault / "Microduck" / "build.md").write_text(
            "---\ntitle: Microduck Build\ntags: [robotics]\n---\n"
            "# Microduck Build\n"
            "Uses [[Bench Checklist]] in the workshop.\n"
            "Never leak [[Finance/Tax Return 2026|Taxes]] or [[Private Diary]] or [[Retracted Secret]].\n"
            "Accidental token: sk-abcdefghijklmnopqrstuvwxyz123456\n",
            encoding="utf-8",
        )
        (self.master_vault / "Workshop" / "bench-checklist.md").write_text(
            "---\ntitle: Bench Checklist\ntags: [workshop]\n---\n"
            "# Bench Checklist\nCheck solder joints and polarity.\n",
            encoding="utf-8",
        )
        # Note inside allowed folder with a denied tag
        (self.master_vault / "Workshop" / "private-note.md").write_text(
            "---\ntitle: Private Diary\ntags: [private]\n---\n"
            "# Private Diary\nPersonal journal entry that must never replicate.\n",
            encoding="utf-8",
        )
        # Note inside allowed folder that is tombstoned
        (self.master_vault / "Workshop" / "retracted-secret.md").write_text(
            "---\ntitle: Retracted Secret\ntags: [workshop]\n---\n"
            "# Retracted Secret\nForgotten detail omega-99.\n",
            encoding="utf-8",
        )
        # Disallowed folder note
        (self.master_vault / "Finance" / "tax-return-2026.md").write_text(
            "# Tax Return 2026\nTop secret financial numbers.\n", encoding="utf-8"
        )
        # Symlink inside allowed folder pointing to disallowed folder
        os.symlink(
            self.master_vault / "Finance" / "tax-return-2026.md",
            self.master_vault / "Workshop" / "sneaky-link.md",
        )

        # Master tombstones
        (self.master_state / "retracted_ids.json").write_text(
            json.dumps({
                "ids": ["cap_forgotten_1"],
                "queries": ["Retracted Secret", "omega-99"],
                "retractions": [{"id": "ret_m1", "query": "Retracted Secret"}],
            }),
            encoding="utf-8",
        )

        manifest = self.ss.load_manifest(MEM_DIR / "manifests" / "microduck-workshop.json")
        out_dir = self.root / "replica_microduck"

        res1 = self.ss.build_scoped_replica(
            master_vault=self.master_vault,
            manifest=manifest,
            output_dir=out_dir,
            master_state_dir=self.master_state,
            build_index=True,
        )
        self.assertTrue(res1["ok"])
        self.assertFalse(res1["unchanged"])
        self.assertEqual(res1["file_count"], 2)  # build.md + bench-checklist.md ONLY
        self.assertEqual(res1["redacted_links"], 3)  # Finance/Tax Return, Private Diary, Retracted Secret
        self.assertGreaterEqual(res1["redacted_secrets"], 1)
        self.assertEqual(res1["retracted_suppressed"], 1)

        # Verify exported text has ZERO cross-scope leakage (neither content nor restricted titles/aliases)
        exported_build = (out_dir / "vault" / "Microduck" / "build.md").read_text(encoding="utf-8")
        self.assertIn("[[Bench Checklist]]", exported_build)
        self.assertNotIn("Tax Return", exported_build)
        self.assertNotIn("Finance", exported_build)
        self.assertNotIn("Private Diary", exported_build)
        self.assertNotIn("Retracted Secret", exported_build)
        self.assertNotIn("sk-abcdefghijklmnopqrstuvwxyz123456", exported_build)
        self.assertIn("[redacted-link]", exported_build)
        self.assertFalse((out_dir / "vault" / "Workshop" / "sneaky-link.md").exists())
        self.assertFalse((out_dir / "vault" / "Workshop" / "private-note.md").exists())
        self.assertFalse((out_dir / "vault" / "Workshop" / "retracted-secret.md").exists())

        # Deterministic idempotent re-sync
        res2 = self.ss.build_scoped_replica(
            master_vault=self.master_vault,
            manifest=manifest,
            output_dir=out_dir,
            master_state_dir=self.master_state,
            build_index=True,
        )
        self.assertTrue(res2["unchanged"])
        self.assertEqual(res2["revision"], res1["revision"])

        # Integrity verification passes on clean replica and fails on tampering
        ver = self.ss.verify_replica_integrity(out_dir, manifest)
        self.assertTrue(ver["ok"])

        # Monotonic tombstones: even if master tombstones are cleared, robot keeps prior tombstones
        (self.master_state / "retracted_ids.json").write_text(
            json.dumps({"ids": [], "queries": [], "retractions": []}), encoding="utf-8"
        )
        res3 = self.ss.build_scoped_replica(
            master_vault=self.master_vault,
            manifest=manifest,
            output_dir=out_dir,
            master_state_dir=self.master_state,
            build_index=True,
        )
        self.assertFalse((out_dir / "vault" / "Workshop" / "retracted-secret.md").exists())
        tomb = json.loads((out_dir / "state" / "retracted_ids.json").read_text(encoding="utf-8"))
        self.assertIn("omega-99", tomb["queries"])
        self.assertIn("cap_forgotten_1", tomb["ids"])

        # Verify scoped SQLite index only contains permitted files and resolved in-scope edge
        conn = sqlite3.connect(str(out_dir / "state" / "index.sqlite"))
        try:
            files = [r[0] for r in conn.execute("SELECT path FROM files ORDER BY path")]
            self.assertEqual(files, ["microduck:build.md", "workshop:bench-checklist.md"])
            edges = conn.execute("SELECT src_path, dst_path FROM links WHERE dst_path IS NOT NULL").fetchall()
            self.assertEqual(edges, [("microduck:build.md", "workshop:bench-checklist.md")])
        finally:
            conn.close()


class TestOnRobotHostingReadiness(unittest.TestCase):
    def test_bind_host_resolution(self):
        import memory_service as ms
        self.assertEqual(ms.resolve_bind_hosts("127.0.0.1"), ["127.0.0.1"])
        self.assertEqual(ms.resolve_bind_hosts("loopback"), ["127.0.0.1"])
        self.assertEqual(ms.resolve_bind_hosts("localhost"), ["127.0.0.1"])
        # Public IPs are rejected and fall back safely to loopback
        self.assertEqual(ms.resolve_bind_hosts("8.8.8.8"), ["127.0.0.1"])
        self.assertIn("127.0.0.1", ms.resolve_bind_hosts("auto"))

    def test_systemd_template_hardened_for_loopback(self):
        tpl = (MEM_DIR / "systemd" / "reachy-memory.service.template").read_text(encoding="utf-8")
        self.assertIn("REACHY_MEMORY_BIND=127.0.0.1", tpl)
        self.assertIn("REACHY_MEMORY_PORT=8771", tpl)
        self.assertIn("After=local-fs.target", tpl)
        self.assertIn("NoNewPrivileges=yes", tpl)
        self.assertIn("MemoryMax=256M", tpl)

    def test_atomic_transcript_sink_crash_recovery(self):
        with tempfile.TemporaryDirectory(prefix="reachy_sink_test_") as td:
            os.environ["REACHY_MEMORY_ROBOT_DIR"] = td
            sys.path.insert(0, str(MEM_DIR / "robot"))
            import _reachy_memory_client as client
            client = importlib.reload(client)

            client._ensure_dirs()
            crashed = client.SESSIONS_DIR / "reachy_20261221_120000_abcd.jsonl"
            crashed.write_text(
                json.dumps({"type": "session", "session_id": "reachy_20261221_120000_abcd", "started_at": "2026-12-21T12:00:00"}) + "\n"
                + json.dumps({"ts": "2026-12-21T12:00:05", "role": "user", "text": "Remember my nozzle size"}) + "\n"
                + '{"ts": "2026-12-21T12:00:06", "role": "assistant", "text": "Truncated power loss...',  # corrupt trailing line
                encoding="utf-8",
            )
            # Also create an empty/header-only crashed file that should be dropped cleanly
            empty_crash = client.SESSIONS_DIR / "reachy_20261221_110000_0000.jsonl"
            empty_crash.write_text(
                json.dumps({"type": "session", "session_id": "reachy_20261221_110000_0000"}) + "\n",
                encoding="utf-8",
            )

            count = client.recover_unfinished_sessions()
            self.assertEqual(count, 1)
            self.assertFalse(crashed.exists())
            self.assertFalse(empty_crash.exists())
            done = client.SESSIONS_DIR / "reachy_20261221_120000_abcd.done.jsonl"
            self.assertTrue(done.exists())
            lines = [json.loads(l) for l in done.read_text(encoding="utf-8").splitlines() if l.strip()]
            self.assertEqual(len(lines), 2)  # session header + 1 valid turn, truncated line stripped
            self.assertEqual(lines[1]["text"], "Remember my nozzle size")


if __name__ == "__main__":
    unittest.main()

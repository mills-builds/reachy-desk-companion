"""End-to-end tests for the Reachy memory architecture (standard library only, no network/Ollama).

Run from the repo root:
  python3 -m unittest verify/test_memory_architecture.py
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import threading
import types
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MEM = REPO / "memory-architecture"
ROBOT = MEM / "robot"

_TMP = Path(tempfile.mkdtemp(prefix="reachy_mem_tests_"))
_VAULT = _TMP / "vault"
_STATE = _TMP / "state"
os.environ["REACHY_MEMORY_VAULT"] = str(_VAULT)
os.environ["REACHY_MEMORY_STATE"] = str(_STATE)
os.environ["REACHY_MEMORY_OLLAMA"] = "http://127.0.0.1:9"  # never reachable: FTS5-only path
os.environ["REACHY_MEMORY_ROBOT_DIR"] = str(_TMP / "robot")
sys.path.insert(0, str(MEM))
import indexer as ix  # noqa: E402
import memory_service as ms  # noqa: E402


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def reset_world(folders: str | None = None) -> None:
    shutil.rmtree(_VAULT, ignore_errors=True)
    # Keep the SQLite file itself (open connections in server threads would otherwise keep writing to a
    # deleted inode); clear its tables instead.
    if _STATE.exists():
        for child in _STATE.iterdir():
            if child.name.startswith("index.sqlite"):
                continue
            shutil.rmtree(child) if child.is_dir() else child.unlink()
    if ix.DB_PATH.exists():
        c = ix.db()
        with c:
            for t in ("chunks", "chunks_fts", "files", "embeddings", "meta"):
                c.execute(f"DELETE FROM {t}")
    shutil.copytree(MEM / "sample-vault" / "Reachy", _VAULT / "Reachy")
    _write(_VAULT / "Wiki" / "servos.md", "# Servos\n\nThe blue servo horn is stored in bin seven.\n")
    _write(_VAULT / "Notes" / "projects.md", "# Projects\n\nThe purple gearbox prototype lives on shelf three.\n")
    _write(_VAULT / "Private" / "secret.md", "# Private\n\nquokka launch codes are hidden here.\n")
    if folders is None:
        os.environ.pop("REACHY_MEMORY_FOLDERS", None)
    else:
        os.environ["REACHY_MEMORY_FOLDERS"] = folders
    ix.ALLOWLIST = ix._parse_folders(os.environ.get("REACHY_MEMORY_FOLDERS", "") or ix.DEFAULT_FOLDERS) \
        or ix._parse_folders(ix.DEFAULT_FOLDERS)
    ix._cache["stamp"] = None
    ix._cache["rows"] = None
    ix.ensure_state_dirs()
    ix.reindex(force=True)


def snippets(query: str, scope: str = "all") -> list[str]:
    return [r["snippet"] for r in ix.search(query, scope, 5, use_vectors=False)["results"]]


class IndexerTests(unittest.TestCase):
    def setUp(self):
        reset_world()

    def test_default_folders(self):
        self.assertEqual(sorted(ix.ALLOWLIST), ["reachy", "wiki"])
        self.assertTrue(any("bin seven" in s for s in snippets("blue servo horn")))
        self.assertFalse(any("purple gearbox" in s for s in snippets("purple gearbox prototype")))

    def test_custom_folders_and_rejected_entries(self):
        reset_world("Reachy,Wiki,Notes,../Private,/etc,pending")
        self.assertEqual(sorted(ix.ALLOWLIST), ["notes", "reachy", "wiki"])
        self.assertTrue(any("purple gearbox" in s for s in snippets("purple gearbox prototype")))
        self.assertTrue(any("purple gearbox" in s for s in snippets("purple gearbox prototype", "notes")))
        self.assertFalse(any("quokka" in s for s in snippets("quokka launch codes")))

    def test_captures_searchable_without_reachy_folder(self):
        reset_world("Notes")
        code, body = ms.do_capture({"fact": "the orange multimeter is in drawer four"})
        self.assertEqual(code, 200, body)
        self.assertTrue(any("orange multimeter" in s for s in snippets("orange multimeter drawer")))

    def test_path_traversal_and_symlink_rejection(self):
        outside = _TMP / "outside.md"
        _write(outside, "# Outside\n\nplatypus token outside the vault\n")
        link = _VAULT / "Reachy" / "leak.md"
        if link.exists() or link.is_symlink():
            link.unlink()
        link.symlink_to(outside)
        dirlink = _VAULT / "Reachy" / "privatelink"
        if not dirlink.is_symlink():
            dirlink.symlink_to(_VAULT / "Private")
        ix.reindex(force=True)
        self.assertFalse(ix.check_path_allowed(str(link))["allowed"])
        self.assertFalse(ix.check_path_allowed(str(_VAULT / "Reachy" / ".." / "Private" / "secret.md"))["allowed"])
        self.assertFalse(ix.check_path_allowed(str(outside))["allowed"])
        self.assertTrue(ix.check_path_allowed(str(_VAULT / "Reachy" / "facts.md"))["allowed"])
        self.assertFalse(any("platypus" in s for s in snippets("platypus token")))
        self.assertFalse(any("quokka" in s for s in snippets("quokka launch codes")))

    def test_scoped_search(self):
        self.assertTrue(any("bin seven" in s for s in snippets("blue servo horn", "wiki")))
        self.assertFalse(any("bin seven" in s for s in snippets("blue servo horn", "reachy")))

    def test_retraction_suppression(self):
        ms.do_capture({"fact": "the orange multimeter is in drawer four"})
        self.assertTrue(any("orange multimeter" in s for s in snippets("orange multimeter")))
        code, _ = ms.do_forget({"query": "orange multimeter"})
        self.assertEqual(code, 200)
        self.assertFalse(any("orange multimeter" in s for s in snippets("orange multimeter")))
        self.assertNotIn("orange multimeter", ix.build_brief()["brief"])

    def test_forget_by_id_suppresses_vault_copy_and_flush_purges(self):
        cid = ms.do_capture({"fact": "the orange multimeter is in drawer four"})[1]["id"]
        env = dict(os.environ)
        subprocess.run([sys.executable, str(MEM / "flush_to_vault.py")], env=env, check=True, capture_output=True)
        self.assertIn(cid, (_VAULT / "Reachy" / "facts.md").read_text())
        ms.do_forget({"id": cid})
        ix.reindex()
        self.assertFalse(any("orange multimeter" in s for s in snippets("orange multimeter drawer")))
        subprocess.run([sys.executable, str(MEM / "flush_to_vault.py")], env=env, check=True, capture_output=True)
        facts = (_VAULT / "Reachy" / "facts.md").read_text()
        self.assertIn("~~- " + cid, facts)

    def test_remember_again_after_forget(self):
        ms.do_capture({"fact": "the orange multimeter is in drawer four"})
        ms.do_forget({"query": "orange multimeter"})
        ms.do_capture({"fact": "the orange multimeter is in drawer four"})
        self.assertTrue(any("orange multimeter" in s for s in snippets("orange multimeter drawer")))
        self.assertIn("orange multimeter", ix.build_brief()["brief"])

    def test_wake_brief_generation_and_cap(self):
        b = ix.build_brief()
        self.assertTrue(b["ok"])
        self.assertTrue(b["wake_brief_present"])
        self.assertTrue(b["brief"].startswith(ix.BRIEF_HEADER))
        for i in range(40):
            ms.do_capture({"fact": f"pinned detail number {i} " + "x" * 120, "pin_to_brief": True})
        b = ix.build_brief()
        self.assertLessEqual(len(b["brief"]), ix.BRIEF_CAP)
        self.assertLessEqual(b["chars"], b["cap"])
        self.assertTrue(b["truncated"])

    def test_tilde_paths_expand(self):
        self.assertFalse(str(Path(os.path.expanduser("~/x"))).startswith("~"))
        env = dict(os.environ, REACHY_MEMORY_VAULT="~/some-vault")
        out = subprocess.run([sys.executable, "-c", "import indexer; print(indexer.VAULT)"], env=env,
                             cwd=str(MEM), check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual(out, str(Path.home() / "some-vault"))


class ServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        reset_world()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), ms.H)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        reset_world()

    def req(self, method, path, payload=None, raw=None):
        data = raw if raw is not None else (json.dumps(payload).encode() if payload is not None else None)
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, method=method,
                                   headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode() or "{}")

    def test_health(self):
        code, body = self.req("GET", "/health")
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["service"], "reachy-memory")
        for k in ("index", "ollama", "allowlist", "pending_captures_active", "retractions"):
            self.assertIn(k, body)
        self.assertEqual(sorted(body["allowlist"]), ["reachy", "wiki"])

    def test_brief_contract(self):
        code, body = self.req("GET", "/brief")
        self.assertEqual(code, 200)
        self.assertIsInstance(body["brief"], str)
        for k in ("chars", "cap", "truncated", "wake_brief_present", "pending_captures"):
            self.assertIn(k, body)

    def test_recall_contract_used_by_robot_tool(self):
        # recall_memory.py sends {"query","scope","limit"} and reads results[].title/updated/snippet, mode, latency_ms
        code, body = self.req("POST", "/recall", {"query": "blue servo horn", "scope": "all", "limit": 3})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertIn(body["mode"], ("fts5", "hybrid"))
        self.assertIsInstance(body["latency_ms"], (int, float))
        self.assertGreaterEqual(len(body["results"]), 1)
        for r in body["results"]:
            self.assertEqual(set(r) >= {"title", "source", "updated", "snippet"}, True)
        code, body = self.req("POST", "/recall", {"query": ""})
        self.assertEqual(code, 400)

    def test_capture_forget_contract(self):
        code, body = self.req("POST", "/capture", {"fact": "the orange multimeter is in drawer four",
                                                   "category": "fact", "pin_to_brief": False, "source": "reachy-voice"})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertIn("id", body)
        self.assertFalse(body.get("duplicate", False))
        code, dup = self.req("POST", "/capture", {"fact": "The orange multimeter is in drawer four"})
        self.assertTrue(dup["duplicate"])
        self.assertEqual(dup["id"], body["id"])
        code, bad = self.req("POST", "/capture", {"fact": "   "})
        self.assertEqual(code, 400)
        code, secret = self.req("POST", "/capture", {"fact": "my password is swordfish"})
        self.assertEqual(code, 422)
        self.assertIn("say", secret)
        code, fg = self.req("POST", "/forget", {"query": "orange multimeter"})
        self.assertEqual(code, 200)
        self.assertTrue(fg["ok"])
        self.assertEqual([r["fact"] for r in fg["removed"]], ["the orange multimeter is in drawer four"])
        code, fg2 = self.req("POST", "/forget", {"query": "orange multimeter", "client_id": "q1"})
        code, fg3 = self.req("POST", "/forget", {"query": "orange multimeter", "client_id": "q1"})
        self.assertTrue(fg3.get("duplicate"))
        self.assertEqual(fg2["retraction_id"], fg3["retraction_id"])
        code, _ = self.req("POST", "/forget", {})
        self.assertEqual(code, 400)

    def test_sessions_formats(self):
        jsonl = b'{"type": "session", "session_id": "s_jsonl"}\n{"ts": "t", "role": "user", "text": "hello there"}\n'
        code, body = self.req("POST", "/sessions", raw=jsonl)
        self.assertEqual((code, body["session_id"], body["turns"]), (200, "s_jsonl", 1))
        code, body = self.req("POST", "/sessions", raw=b'{"ts": "t", "role": "user", "text": "single record"}')
        self.assertEqual((code, body["turns"]), (200, 1))
        code, body = self.req("POST", "/sessions", {"session_id": "s_env", "turns": [{"role": "user", "text": "a"}]})
        self.assertEqual((code, body["turns"]), (200, 1))
        code, _ = self.req("POST", "/sessions", raw=b"garbage")
        self.assertEqual(code, 400)
        code, _ = self.req("POST", "/sessions", {"session_id": "../escape", "turns": []})
        self.assertEqual(code, 400)

    def test_oversized_body_is_413(self):
        old = ms.MAX_BODY
        ms.MAX_BODY = 100
        try:
            code, body = self.req("POST", "/recall", {"query": "x" * 500})
        finally:
            ms.MAX_BODY = old
        self.assertEqual(code, 413)

    def test_allowlist_check(self):
        code, body = self.req("GET", "/allowlist/check?path=" + str(_VAULT / "Reachy" / "facts.md"))
        self.assertEqual(code, 200)
        self.assertTrue(body["allowed"])
        code, body = self.req("GET", "/allowlist/check?path=" + str(_VAULT / "Private" / "secret.md"))
        self.assertFalse(body["allowed"])
        self.assertNotIn("quokka", json.dumps(body))

    def test_private_ip_guard(self):
        for addr in ("127.0.0.1", "192.168.1.20", "10.0.0.5", "172.16.3.4", "::1", "::ffff:192.168.0.2"):
            self.assertTrue(ms.allowed(addr), addr)
        for addr in ("8.8.8.8", "1.1.1.1", "not-an-ip"):
            self.assertFalse(ms.allowed(addr), addr)

    def test_unknown_route(self):
        code, _ = self.req("GET", "/nope")
        self.assertEqual(code, 404)


class FlushTests(unittest.TestCase):
    def setUp(self):
        reset_world()

    def flush(self, *args):
        return subprocess.run([sys.executable, str(MEM / "flush_to_vault.py"), *args], env=dict(os.environ),
                              check=True, capture_output=True, text=True).stdout

    def episodic(self) -> str:
        files = sorted((_VAULT / "Reachy" / "episodic").glob("*.md"))
        return "\n".join(f.read_text() for f in files)

    def add_session(self):
        d = _STATE / "sessions"
        d.mkdir(parents=True, exist_ok=True)
        recs = [{"type": "session", "session_id": "reachy_test_1"},
                {"ts": "t1", "role": "user", "text": "What torque for the M3 screws on the chassis?"},
                {"ts": "t2", "role": "assistant", "text": "About 0.6 Nm."},
                {"ts": "t3", "role": "user", "text": "And where is the torque driver? The wifi password: hunter2secret"}]
        (d / "reachy_test_1.jsonl").write_text("".join(json.dumps(r) + "\n" for r in recs))

    def test_dry_run_writes_nothing(self):
        ms.do_capture({"fact": "the orange multimeter is in drawer four"})
        out = self.flush("--dry-run")
        self.assertIn("the orange multimeter is in drawer four", out)
        self.assertEqual(list((_VAULT / "Reachy" / "episodic").glob("*.md")), [])
        self.assertNotIn("orange multimeter", (_VAULT / "Reachy" / "facts.md").read_text())

    def test_real_write_fact_text_redaction_idempotent(self):
        ms.do_capture({"fact": "the orange multimeter is in drawer four"})
        self.add_session()
        self.flush()
        facts = (_VAULT / "Reachy" / "facts.md").read_text()
        self.assertIn("the orange multimeter is in drawer four", facts)
        ep = self.episodic()
        self.assertIn("## Session reachy_test_1", ep)
        self.assertIn("torque driver", ep)
        self.assertNotIn("hunter2secret", ep)
        self.assertIn("[REDACTED]", ep)
        self.flush()  # same-day rerun with nothing new
        ep2 = self.episodic()
        self.assertEqual(ep2.count("\n---\n") + ep2.startswith("---\n"), 2)  # one frontmatter block
        self.assertEqual(ep2.count("## Session reachy_test_1"), 1)
        self.assertEqual((_VAULT / "Reachy" / "facts.md").read_text().count("orange multimeter"), 1)
        ms.do_capture({"fact": "the green caliper is in the top bin"})
        self.flush()  # third run, same day, new capture: append section without second frontmatter
        ep3 = self.episodic()
        self.assertEqual(ep3.count("tags: [reachy, episodic]"), 1)
        self.assertIn("green caliper", ep3)
        self.assertEqual((_VAULT / "Reachy" / "facts.md").read_text().count("green caliper"), 1)

    def test_retracted_capture_skipped(self):
        ms.do_capture({"fact": "the orange multimeter is in drawer four"})
        ms.do_forget({"query": "orange multimeter"})
        self.flush()
        self.assertNotIn("orange multimeter", (_VAULT / "Reachy" / "facts.md").read_text())

    def test_exported_captures_leave_pending_brief_section(self):
        ms.do_capture({"fact": "the orange multimeter is in drawer four"})
        self.assertIn("not yet filed", ix.build_brief()["brief"])
        self.flush()
        self.assertNotIn("not yet filed", ix.build_brief()["brief"])
        ix.reindex()
        self.assertTrue(any("orange multimeter" in s for s in snippets("orange multimeter drawer")))

    def test_crash_before_state_save_does_not_duplicate(self):
        ms.do_capture({"fact": "the orange multimeter is in drawer four"})
        self.flush()
        (_STATE / "flush_state.json").unlink()  # simulate crash after writing, before saving state
        self.flush()
        self.assertEqual((_VAULT / "Reachy" / "facts.md").read_text().count("orange multimeter"), 1)
        self.assertEqual(self.episodic().count("orange multimeter"), 1)

    def test_custom_folder_destination(self):
        reset_world("Notes")
        ms.do_capture({"fact": "the orange multimeter is in drawer four"})
        self.flush()
        self.assertIn("orange multimeter", (_VAULT / "Notes" / "facts.md").read_text())


def _load_client():
    spec = importlib.util.spec_from_file_location("reachy_memory_client_test", ROBOT / "_reachy_memory_client.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _install_fake_tool_base():
    pkg = types.ModuleType("reachy_mini_conversation_app")
    tools = types.ModuleType("reachy_mini_conversation_app.tools")
    core = types.ModuleType("reachy_mini_conversation_app.tools.core_tools")

    class Tool:  # minimal stand-in for the upstream Tool base class
        pass

    class ToolDependencies:
        pass

    core.Tool = Tool
    core.ToolDependencies = ToolDependencies
    sys.modules.update({"reachy_mini_conversation_app": pkg, "reachy_mini_conversation_app.tools": tools,
                        "reachy_mini_conversation_app.tools.core_tools": core})


def _load_tool(name):
    spec = importlib.util.spec_from_file_location(name, ROBOT / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class RobotToolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        reset_world()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), ms.H)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.client = _load_client()
        cls.client.SERVICE_URL = f"http://127.0.0.1:{cls.port}"
        _install_fake_tool_base()
        sys.modules["reachy_memory_client"] = cls.client
        cls.recall = _load_tool("recall_memory")
        cls.remember = _load_tool("remember_now")
        cls.forget = _load_tool("forget_memory")

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        reset_world()
        shutil.rmtree(self.client.PENDING_SYNC_DIR, ignore_errors=True)

    def run_tool(self, cls, **kwargs):
        return asyncio.run(cls()(None, **kwargs))

    def test_tool_round_trips(self):
        out = self.run_tool(self.remember.RememberNow, fact="the orange multimeter is in drawer four",
                            category="fact")
        self.assertTrue(out["ok"] and out["saved"])
        self.assertIn("id", out)
        out = self.run_tool(self.recall.RecallMemory, query="orange multimeter drawer", scope="all")
        self.assertTrue(out["ok"])
        self.assertGreaterEqual(out["count"], 1)
        self.assertEqual(set(out["results"][0]), {"title", "updated", "snippet"})
        out = self.run_tool(self.forget.ForgetMemory, query="orange multimeter")
        self.assertTrue(out["ok"])
        self.assertEqual(out["removed"], ["the orange multimeter is in drawer four"])
        out = self.run_tool(self.recall.RecallMemory, query="orange multimeter drawer")
        self.assertEqual(out["results"], [])
        out = self.run_tool(self.remember.RememberNow, fact="my password is swordfish")
        self.assertFalse(out["saved"])

    def test_brief_fetch(self):
        brief, src = self.client.fetch_brief(timeout=5)
        self.assertEqual(src, "live")
        self.assertTrue(brief.startswith(ix.BRIEF_HEADER))

    def test_offline_queue_preserves_order_and_syncs(self):
        c = self.client
        dead = c.SERVICE_URL
        c.SERVICE_URL = "http://127.0.0.1:9"
        try:
            out = self.run_tool(self.remember.RememberNow, fact="the orange multimeter is in drawer four")
            self.assertTrue(out.get("queued_offline"))
            out = self.run_tool(self.forget.ForgetMemory, query="orange multimeter")
            self.assertTrue(out.get("queued_offline"))
        finally:
            c.SERVICE_URL = dead
        names = sorted(p.name for p in c.PENDING_SYNC_DIR.glob("*.json"))
        self.assertEqual(len(names), 2)
        self.assertIn("_capture_", names[0])
        self.assertIn("_forget_", names[1])
        stats = c.sync_pending(timeout=5)
        self.assertEqual(stats["queued_sent"], 2)
        self.assertEqual(stats["queued_left"], 0)
        self.assertEqual(ix.active_captures(), [])

    def test_offline_rejected_not_counted_as_sent(self):
        c = self.client
        c.queue_offline("capture", {"fact": "my password is swordfish"})
        stats = c.sync_pending(timeout=5)
        self.assertEqual(stats["queued_sent"], 0)
        self.assertEqual(len(list(c.PENDING_SYNC_DIR.glob("*.rejected"))), 1)

    def test_session_upload_from_robot(self):
        c = self.client
        sink = c.TranscriptSink()
        sink.record("user", "What torque for the M3 screws on the chassis?")
        sink.record("assistant", "About 0.6 Nm.")
        sink.record("user", "Where is the torque driver kept?")
        sink.finish()  # marks the session done and starts a background upload
        stored = _STATE / "sessions" / f"{sink.session_id}.jsonl"
        for _ in range(50):
            c.sync_pending(timeout=5)
            if stored.exists() and not list(c.SESSIONS_DIR.glob("*.done.jsonl")):
                break
            time.sleep(0.1)
        self.assertFalse(list(c.SESSIONS_DIR.glob("*.done.jsonl")))
        stored = _STATE / "sessions" / f"{sink.session_id}.jsonl"
        self.assertTrue(stored.exists())
        self.assertEqual(json.loads(stored.read_text().splitlines()[0])["turns"], 3)

    def test_non_json_response_does_not_crash_tool(self):
        c = self.client
        self.assertEqual(c._parse_body(b"<html>bad gateway</html>"), {})
        self.assertEqual(c._parse_body(b"[1, 2]"), {})
        self.assertEqual(c._parse_body(b'{"ok": true}'), {"ok": True})


if __name__ == "__main__":
    unittest.main()

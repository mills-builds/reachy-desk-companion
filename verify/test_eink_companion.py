"""Offline end-to-end tests for eink-companion and timer<->e-ink contracts.

Runs using Python stdlib unittest (plus Pillow if installed) with mocked USB serial.
"""
from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import os
import pathlib
import plistlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
import zipfile
import zlib
from http.server import ThreadingHTTPServer

REPO = pathlib.Path(__file__).resolve().parent.parent
HOST_DIR = REPO / "eink-companion" / "host"
ROBOT_DIR = REPO / "eink-companion" / "robot"
TIMER_DIR = REPO / "tools" / "timer"

try:
    import PIL  # noqa: F401
    HAS_PIL = True
except ImportError:
    HAS_PIL = False


def _load_module(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeBoard:
    """In-memory mock for eink_host.Board."""

    def __init__(self, replies):
        self._replies = list(replies)
        self.calls = 0
        self.log = []
        self.closed = False

    def frame(self, data, timeout=40):
        self.calls += 1
        crc = zlib.crc32(data) & 0xFFFFFFFF
        rep = self._replies.pop(0) if self._replies else f"OK FRAME crc={crc:08x}"
        if rep == "OK":
            rep = f"OK FRAME crc={crc:08x}"
        self.log.append(f"< {rep}")
        return rep, crc

    def close(self):
        self.closed = True


@unittest.skipUnless(HAS_PIL, "Pillow not installed")
class EinkHostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if str(HOST_DIR) not in sys.path:
            sys.path.insert(0, str(HOST_DIR))
        import eink_host
        import screens
        import screen_voice
        import display_service

        cls.eink_host = eink_host
        cls.screens = screens
        cls.sv = screen_voice
        cls.ds = display_service

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="reachy_eink_test_"))
        self.orig_state = self.sv.STATE_PATH
        self.orig_preview = self.eink_host.PREVIEW_DIR
        self.orig_last = self.ds.LAST_PATH
        self.orig_log_dir = self.ds.LOG_DIR
        self.orig_log_path = self.ds.LOG_PATH
        self.orig_frame = self.ds.FRAME_PATH
        self.orig_frame_meta = self.ds.FRAME_META_PATH

        self.sv.STATE_PATH = str(self.tmp / "state" / "screen_state.json")
        self.eink_host.PREVIEW_DIR = str(self.tmp / "previews")
        self.ds.LAST_PATH = str(self.tmp / "state" / "last_screen.json")
        self.ds.LOG_DIR = str(self.tmp / "logs")
        self.ds.LOG_PATH = str(self.tmp / "logs" / "display_service.log")
        self.ds.FRAME_PATH = str(self.tmp / "state" / "current_frame.bin")
        self.ds.FRAME_META_PATH = str(self.tmp / "state" / "current_frame.json")
        self.ds.LAST_STORY_DONE = 0.0
        self.ds.LAST_PORTRAIT_DONE = 0.0
        self.ds.LAST_PORTRAIT_KEY = None
        self.ds.LAST_PORTRAIT_RES = None

    def tearDown(self):
        self.sv.STATE_PATH = self.orig_state
        self.eink_host.PREVIEW_DIR = self.orig_preview
        self.ds.LAST_PATH = self.orig_last
        self.ds.LOG_DIR = self.orig_log_dir
        self.ds.LOG_PATH = self.orig_log_path
        self.ds.FRAME_PATH = self.orig_frame
        self.ds.FRAME_META_PATH = self.orig_frame_meta
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_story_mode_end_to_end(self):
        board = FakeBoard(["OK", "OK", "OK", "OK"])
        r1 = self.sv.handle(tool_args={"action": "story", "scene": 1}, send=True, board=board)
        self.assertTrue(r1["sent"])
        self.assertEqual(r1["story"]["scene"], 1)
        self.assertEqual(r1["story"]["total"], len(self.sv.STORY["scenes"]))
        self.assertTrue(r1["story"]["has_next"])
        self.assertFalse(r1["story"]["is_last"])
        self.assertTrue(os.path.exists(r1["preview"]))

        r2 = self.sv.handle(tool_args={"action": "story_next"}, send=True, board=board)
        self.assertEqual(r2["story"]["scene"], 2)

        r4 = self.sv.handle(tool_args={"action": "story", "scene": 99}, send=True, board=board)
        self.assertEqual(r4["story"]["scene"], len(self.sv.STORY["scenes"]))
        self.assertTrue(r4["story"]["is_last"])
        self.assertFalse(r4["story"]["has_next"])

    def test_flashcards_and_house_art(self):
        # Parser precedence for "next flashcard"
        _, parsed = self.sv.parse_utterance("Reachy, use your screen, next flashcard")
        self.assertEqual(parsed["action"], "flash_next")

        board = FakeBoard(["OK"] * 6)
        r1 = self.sv.handle(tool_args={"action": "flash"}, send=True, board=board)
        self.assertTrue(r1["sent"])
        r_ans = self.sv.handle(tool_args={"action": "flash_answer"}, send=True, board=board)
        self.assertEqual(r_ans["say"], self.sv.FLASHCARDS[0]["answer"])

        # Advance to card 4 (house) and verify non-blank artwork in drawing area
        for _ in range(3):
            r_next = self.sv.handle(tool_args={"action": "flash_next"}, send=True, board=board)
        self.assertTrue(r_next["sent"])
        house_img = self.screens.flashcard(self.sv.FLASHCARDS[3], answer=False, index=4, total=4)
        crop = house_img.crop((200, 90, 600, 340))
        self.assertLess(crop.getextrema()[0], 255, "House flashcard drawing region should have dark pixels")

    def test_self_portrait_fallback_without_asset(self):
        r = self.sv.handle(tool_args={"action": "portrait", "self_portrait": True}, send=False)
        self.assertTrue(r.get("preview") and os.path.exists(r["preview"]))
        self.assertIn("portrait", r["say"].lower())

    def test_example_state_and_legacy_migration(self):
        ex = HOST_DIR / "state.example" / "screen_state.example.json"
        os.makedirs(os.path.dirname(self.sv.STATE_PATH), exist_ok=True)
        shutil.copy2(ex, self.sv.STATE_PATH)
        r = self.sv.handle(tool_args={"action": "show_list", "list": "today"}, send=False)
        self.assertTrue(r.get("preview"))

        # Legacy schema with today.items instead of today.tasks
        with open(self.sv.STATE_PATH, "w") as f:
            json.dump({"today": {"title": "Today", "items": [{"text": "Legacy task", "done": False}]}}, f)
        st = self.sv.load_state()
        self.assertEqual(st["today"]["tasks"][0]["text"], "Legacy task")

        # Corrupt JSON gets backed up instead of silently lost
        with open(self.sv.STATE_PATH, "w") as f:
            f.write("{corrupt json")
        st2 = self.sv.load_state()
        self.assertEqual(st2["today"]["tasks"], [])
        backups = list((self.tmp / "state").glob("screen_state.json.corrupt.*"))
        self.assertEqual(len(backups), 1)

    def test_large_lists_never_crash_pillow(self):
        for n in (0, 1, 16, 17, 50, 100):
            items = [f"Task number {i}" for i in range(n)]
            img = self.screens.today_list(items)
            self.assertEqual(img.size, (800, 480))
            simg = self.screens.shopping_list(items)
            self.assertEqual(simg.size, (800, 480))

    def test_show_steps_is_non_destructive(self):
        board = FakeBoard(["OK", "OK"])
        self.sv.handle(tool_args={"action": "set_list", "items": ["Keep me"]}, send=True, board=board)
        r = self.sv.handle(
            tool_args={"action": "show_steps", "title": "Crimp Plug", "steps": ["Strip wire", "Crimp pin", "Meter check"]},
            send=True,
            board=board,
        )
        self.assertTrue(r["sent"])
        st = self.sv.load_state()
        self.assertEqual([t["text"] for t in st["today"]["tasks"]], ["Keep me"])

    def test_send_false_preserves_state_byte_for_byte(self):
        board = FakeBoard(["OK"])
        self.sv.handle(tool_args={"action": "set_list", "items": ["Important task"]}, send=True, board=board)
        before = pathlib.Path(self.sv.STATE_PATH).read_bytes()

        r = self.sv.handle(tool_args={"action": "clear_list", "list": "today"}, send=False)
        self.assertFalse(r["sent"])
        self.assertEqual(pathlib.Path(self.sv.STATE_PATH).read_bytes(), before)

    def test_firmware_err_crc_triggers_retries(self):
        fake = FakeBoard(["ERR CRC", "ERR FRAME TIMEOUT", "OK"])
        orig_board_cls = self.eink_host.Board
        orig_sleep = self.ds.time.sleep
        self.eink_host.Board = lambda *a, **kw: fake
        self.ds.time.sleep = lambda _s: None
        try:
            res = self.ds.process({"action": "clear", "send": True}, "127.0.0.1")
        finally:
            self.eink_host.Board = orig_board_cls
            self.ds.time.sleep = orig_sleep

        self.assertTrue(res["ok"])
        self.assertTrue(res["sent"])
        self.assertEqual(fake.calls, 3)

    def test_http_validation_and_preview_preservation(self):
        srv = ThreadingHTTPServer(("127.0.0.1", 0), self.ds.H)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            def post(path, payload):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=json.dumps(payload).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=10) as resp:
                        return resp.status, json.loads(resp.read().decode())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode())

            # Validation errors return HTTP 400 (not 500)
            code, body = post("/screen", {})
            self.assertEqual(code, 400)
            code, body = post("/screen", {"action": "add", "send": False})
            self.assertEqual(code, 400)
            code, body = post("/screen", {"action": "timer", "minutes": "bad", "send": False})
            self.assertEqual(code, 400)
            code, body = post("/screen", {"action": "clear", "send": "false"})
            self.assertEqual(code, 200)
            self.assertFalse(body["sent"])

            # /preview stays available after a no-image remove miss
            code, _ = post("/screen", {"action": "remove", "item": "nonexistent", "send": False})
            self.assertEqual(code, 200)
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/preview", timeout=10) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers["Content-Type"], "image/png")

            # Spoken question about tomorrow's list does not overwrite tomorrow state
            code, _ = post("/screen", {"utterance": "What is on tomorrow's list?", "send": False})
            self.assertEqual(code, 200)
            self.assertNotEqual(_.get("action", {}).get("action"), "save_tomorrow")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_timer_sync_and_active_sorting(self):
        board = FakeBoard(["OK", "OK"])
        now = time.time()
        r = self.sv.handle(
            tool_args={
                "action": "sync_timers",
                "timers": [
                    {"timer_id": "t_exp", "label": "Expired", "ends_at": now - 10},
                    {"timer_id": "t_live", "label": "Pasta", "ends_at": now + 300},
                ],
            },
            send=True,
            board=board,
        )
        self.assertTrue(r["sent"])
        st = self.sv.load_state()
        self.assertEqual(len(st["timers"]), 2)
        r2 = self.sv.handle(tool_args={"action": "cancel_timer", "timer_id": "t_live"}, send=True, board=board)
        self.assertTrue(r2["sent"])
        st2 = self.sv.load_state()
        self.assertEqual([t["timer_id"] for t in st2["timers"]], ["t_exp"])


class ContractAndInfraTests(unittest.TestCase):
    def test_robot_screen_actions_match_host(self):
        # Stub reachy_mini_conversation_app so robot/screen.py imports offline
        pkg = types.ModuleType("reachy_mini_conversation_app")
        tools_mod = types.ModuleType("reachy_mini_conversation_app.tools")
        core_mod = types.ModuleType("reachy_mini_conversation_app.tools.core_tools")
        core_mod.Tool = object
        core_mod.ToolDependencies = object
        sys.modules.setdefault("reachy_mini_conversation_app", pkg)
        sys.modules.setdefault("reachy_mini_conversation_app.tools", tools_mod)
        sys.modules.setdefault("reachy_mini_conversation_app.tools.core_tools", core_mod)

        robot_screen = _load_module("test_robot_screen", ROBOT_DIR / "screen.py")
        if str(HOST_DIR) not in sys.path:
            sys.path.insert(0, str(HOST_DIR))
        if HAS_PIL:
            import display_service
            host_actions = set(display_service.ACTIONS)
            for act in robot_screen.ACTIONS:
                if act == "utterance":
                    continue
                mapped = robot_screen.MAP.get(act, act)
                self.assertIn(mapped, host_actions, f"Robot action {act!r} -> {mapped!r} missing from host ACTIONS")

    def test_timer_manager_url_normalization_and_cancel_sync(self):
        tm_mod = _load_module("test_timer_manager", TIMER_DIR / "_timer_manager.py")
        orig_url = os.environ.get("REACHY_EINK_URL")
        orig_svc = os.environ.get("REACHY_EINK_SERVICE")
        try:
            os.environ.pop("REACHY_EINK_URL", None)
            os.environ["REACHY_EINK_SERVICE"] = "http://192.168.1.50:8770"
            self.assertEqual(tm_mod._resolve_eink_url(), "http://192.168.1.50:8770/screen")
            os.environ["REACHY_EINK_URL"] = "http://192.168.1.50:8770/screen/"
            self.assertEqual(tm_mod._resolve_eink_url(), "http://192.168.1.50:8770/screen")
        finally:
            if orig_url is None:
                os.environ.pop("REACHY_EINK_URL", None)
            else:
                os.environ["REACHY_EINK_URL"] = orig_url
            if orig_svc is None:
                os.environ.pop("REACHY_EINK_SERVICE", None)
            else:
                os.environ["REACHY_EINK_SERVICE"] = orig_svc

        # Verify cancel_timers fires sync_timers to e-ink when show_on_screen=True
        posted = []

        async def _run():
            mgr = tm_mod.TimerManager()
            async def fake_post(payload):
                posted.append(payload)
                return {"ok": True, "sent": True}
            mgr._post_eink = fake_post
            res = await mgr.set_timer(60, label="Tea", show_on_screen=True)
            await asyncio.sleep(0.05)
            mgr.cancel_timers(timer_id=res["timer_id"])
            await asyncio.sleep(0.05)

        asyncio.run(_run())
        self.assertEqual([p["action"] for p in posted], ["timer", "sync_timers"])
        self.assertIn("timer_id", posted[0])
        self.assertIn("ends_at", posted[0])
        self.assertEqual(posted[1]["timers"], [])

    def test_firmware_layout_and_vendor_validation(self):
        ino = REPO / "eink-companion" / "firmware" / "epd_companion" / "epd_companion.ino"
        self.assertTrue(ino.is_file(), "Arduino sketch must live in epd_companion/epd_companion.ino")
        self.assertIn("ERR LINE TOO LONG", ino.read_text(encoding="utf-8"))

        # Incomplete zip must fail nonzero
        with tempfile.TemporaryDirectory() as td:
            bad_zip = pathlib.Path(td) / "incomplete.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("demo/epd_7inch5_bw/epd_7inch5_bw.h", "// stub")
            proc = subprocess.run(
                ["bash", str(REPO / "eink-companion" / "firmware" / "fetch_vendor_drivers.sh"), str(bad_zip)],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("Missing required vendor driver files", proc.stderr)

    def test_template_rendering_and_plist_validity(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_repo = pathlib.Path(td) / "repo"
            shutil.copytree(REPO / "scripts", tmp_repo / "scripts")
            shutil.copytree(REPO / "eink-companion" / "host" / "launchd", tmp_repo / "eink-companion" / "host" / "launchd")
            shutil.copytree(REPO / "eink-companion" / "host" / "systemd", tmp_repo / "eink-companion" / "host" / "systemd")
            shutil.copy2(REPO / "eink-companion" / "host" / "morning_list.sh.template", tmp_repo / "eink-companion" / "host" / "morning_list.sh.template")
            cfg = tmp_repo / "config.yaml"
            cfg.write_text(
                'host:\n'
                '  home_dir: "/Users/test user"\n'
                '  repo_dir: "/Users/test user/reachy-desk-companion"\n'
                '  vault_dir: "/Users/test user/vault"\n'
                '  lan_ip: "192.168.1.50"\n'
                '  eink_port: 8888\n'
                '  eink_serial_port: "/dev/cu.usbmodem1234"\n',
                encoding="utf-8",
            )
            proc = subprocess.run(
                [sys.executable, str(tmp_repo / "scripts" / "render_templates.py"), "--config", str(cfg)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            plist_path = tmp_repo / "eink-companion" / "host" / "launchd" / "com.reachy.eink-display.plist"
            pl = plistlib.loads(plist_path.read_bytes())
            self.assertEqual(pl["EnvironmentVariables"]["EINK_SERVICE_PORT"], "8888")
            self.assertEqual(pl["EnvironmentVariables"]["EINK_PORT"], "/dev/cu.usbmodem1234")
            msh = (tmp_repo / "eink-companion" / "host" / "morning_list.sh").read_text(encoding="utf-8")
            self.assertIn("127.0.0.1:8888/screen", msh)
            self.assertIn('LOG="/Users/test user/.reachy-eink/logs/morning_list.log"', msh)


if __name__ == "__main__":
    unittest.main()

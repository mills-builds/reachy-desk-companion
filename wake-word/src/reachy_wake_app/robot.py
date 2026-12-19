"""Robot control through the local daemon REST API (daemon v1.16.0 endpoints). Only talks to the daemon.

wake:  POST /api/motors/set_mode/enabled   (motors are limp/disabled after goto_sleep; the daemon's own
                                            antenna-touch wake does the same before wake_up)
       POST /api/move/play/wake_up
       POST /api/apps/start-app/<conversation_app>   (after wake_up finished; skipped if already running)
sleep: POST /api/apps/stop-current-app     (only if the conversation app is the running app)
       POST /api/move/play/goto_sleep       (ends with motors disabled)
state: GET  /api/motors/status              -> {"mode": "enabled"|"disabled"|...}; disabled => asleep
apps:  GET  /api/apps/current-app-status    -> null or {"info": {"name": ...}, "state": ...}
"""
import json
import logging
import threading
import time
import urllib.error
import urllib.request

log = logging.getLogger("reachy_wake_app.robot")


class DaemonRobot:
    def __init__(self, base_url="http://127.0.0.1:8000", wake_enables_motors=True, timeout=10.0,
                 conversation_app="reachy_mini_conversation_app", parallel_app_start=False):
        self.base = base_url.rstrip("/")
        self.wake_enables_motors = wake_enables_motors
        self.timeout = timeout
        self.conversation_app = (conversation_app or "").strip()
        # Starting the conversation app while the head is still in the sleep pose makes it run its own
        # wake_up (app_lifecycle.wake_up_if_sleeping), which fights our wake_up. So default is sequential.
        self.parallel_app_start = parallel_app_start
        self._lock = threading.Lock()

    def _req(self, method, path, timeout=None):
        req = urllib.request.Request(self.base + path, data=b"" if method == "POST" else None, method=method)
        with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
            body = r.read().decode() or "null"
            return r.status, json.loads(body)

    def motor_mode(self):
        try:
            _, d = self._req("GET", "/api/motors/status")
            return d.get("mode")
        except Exception as e:
            log.warning("GET /api/motors/status failed: %s", e)
            return None

    def robot_state(self):
        """'asleep' if motors are disabled (limp, as after goto_sleep or boot), 'awake' if enabled."""
        m = self.motor_mode()
        if m is None:
            return None
        return "asleep" if m == "disabled" else "awake"

    def current_app(self):
        """(name, state) of the running app, (None, None) if none, or None if the daemon is unreachable."""
        try:
            _, d = self._req("GET", "/api/apps/current-app-status")
        except Exception as e:
            log.warning("GET /api/apps/current-app-status failed: %s", e)
            return None
        if not d:
            return (None, None)
        return ((d.get("info") or {}).get("name"), d.get("state"))

    def wait_moves_done(self, timeout=15.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                _, running = self._req("GET", "/api/move/running")
                if not running:
                    return True
            except Exception:
                return False
            time.sleep(0.2)
        return False

    def start_conversation_app(self):
        if not self.conversation_app:
            return None
        cur = self.current_app()
        if cur and cur[0] == self.conversation_app and cur[1] in ("starting", "running"):
            log.info("conversation app %s already %s", cur[0], cur[1])
            return "already_running"
        if cur and cur[0] and cur[0] != self.conversation_app and cur[1] in ("starting", "running"):
            log.warning("another app is running (%s); not starting %s", cur[0], self.conversation_app)
            return "other_app_running"
        try:
            s, d = self._req("POST", f"/api/apps/start-app/{self.conversation_app}")
            log.info("POST /api/apps/start-app/%s -> %s %s", self.conversation_app, s, d)
            return s
        except urllib.error.HTTPError as e:
            log.warning("start-app %s failed: HTTP %s %s", self.conversation_app, e.code, e.read()[:200])
            return e.code

    def stop_conversation_app(self):
        """Stop the current app only if it is the conversation app."""
        if not self.conversation_app:
            return None
        cur = self.current_app()
        if not cur or not cur[0]:
            return "none_running"
        if cur[0] != self.conversation_app:
            log.info("running app is %s, not %s; leaving it alone", cur[0], self.conversation_app)
            return "other_app_running"
        try:
            s, d = self._req("POST", "/api/apps/stop-current-app", timeout=40.0)
            log.info("POST /api/apps/stop-current-app -> %s %s", s, d)
            return s
        except urllib.error.HTTPError as e:
            log.warning("stop-current-app failed: HTTP %s", e.code)
            return e.code

    def wake(self):
        with self._lock:
            if self.wake_enables_motors and self.motor_mode() == "disabled":
                s, _ = self._req("POST", "/api/motors/set_mode/enabled")
                log.info("POST /api/motors/set_mode/enabled -> %s", s)
            app_thread = None
            if self.conversation_app and self.parallel_app_start:
                app_thread = threading.Thread(target=self.start_conversation_app, daemon=True)
                app_thread.start()
            s, d = self._req("POST", "/api/move/play/wake_up")
            log.info("POST /api/move/play/wake_up -> %s %s", s, d)
            self.wait_moves_done()
            if app_thread is not None:
                app_thread.join(timeout=30)
            elif self.conversation_app:
                self.start_conversation_app()
            return s

    def sleep(self):
        with self._lock:
            self.stop_conversation_app()
            if self.robot_state() == "asleep":
                log.info("already asleep after stopping the app; skipping goto_sleep")
                return None
            s, d = self._req("POST", "/api/move/play/goto_sleep")
            log.info("POST /api/move/play/goto_sleep -> %s %s", s, d)
            self.wait_moves_done()
            return s

    def sync(self):
        """Called periodically by the loop. Returns 'asleep', 'awake' or None.
        If the motors are limp (the conversation app's go_to_sleep tool or inactivity timeout ran goto_sleep)
        but the conversation app is still running, stop it."""
        st = self.robot_state()
        if st == "asleep" and self.conversation_app:
            cur = self.current_app()
            if cur and cur[0] == self.conversation_app and cur[1] in ("starting", "running"):
                if self._lock.acquire(blocking=False):
                    try:
                        log.info("motors disabled while %s is running: stopping it", self.conversation_app)
                        self.stop_conversation_app()
                    finally:
                        self._lock.release()
        return st


class DryRunRobot:
    """Logs intended actions only; reads state from the daemon if it is reachable."""

    def __init__(self, inner: DaemonRobot | None = None, initial="asleep"):
        self.inner = inner
        self.state = initial
        self.calls = []

    def robot_state(self):
        if self.inner is not None:
            s = self.inner.robot_state()
            if s is not None:
                return s
        return self.state

    def sync(self):
        return self.robot_state()

    def wake(self):
        log.info("[dry-run] would wake: enable motors if disabled, wake_up, start conversation app")
        self.calls.append("wake")
        self.state = "awake"

    def sleep(self):
        log.info("[dry-run] would sleep: stop conversation app, goto_sleep")
        self.calls.append("sleep")
        self.state = "asleep"

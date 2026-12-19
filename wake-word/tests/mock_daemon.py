"""Mock of the Reachy Mini daemon v1.16.0 REST endpoints used by reachy_wake_app (for box tests).
Includes apps endpoints. Moves take MOVE_S seconds; the conversation app takes APP_START_S to go running.
Control: POST /mock/app_sleep  -> simulates the conversation app's go_to_sleep tool (goto_sleep, app exits)
         POST /mock/app_crash  -> app exits without sleeping (motors stay enabled)
GET /mock/state -> full mock state and call log.
"""
import json, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MOVE_S = 2.0
APP_START_S = 5.0
APP = "reachy_mini_conversation_app"
S = {"mode": "disabled", "app": None, "app_state": None, "calls": [], "moves": 0}
L = threading.Lock()

def finish_move(after):
    time.sleep(MOVE_S)
    with L:
        S["moves"] -= 1
        after()

def app_running_later():
    time.sleep(APP_START_S)
    with L:
        if S["app"] == APP and S["app_state"] == "starting":
            S["app_state"] = "running"

class H(BaseHTTPRequestHandler):
    def _send(self, obj, code=200):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def log_message(self, *a): pass
    def do_GET(self):
        with L:
            if self.path.startswith("/api/motors/status"):
                return self._send({"mode": S["mode"]})
            if self.path.startswith("/api/move/running"):
                return self._send([{"uuid": "m"}] * S["moves"])
            if self.path.startswith("/api/apps/current-app-status"):
                if S["app"] is None:
                    return self._send(None)
                return self._send({"info": {"name": S["app"], "source_kind": "installed"}, "state": S["app_state"], "error": None})
            if self.path.startswith("/mock/state"):
                return self._send(S)
        self._send({"detail": "not found"}, 404)
    def do_POST(self):
        with L:
            S["calls"].append((round(time.time(), 2), self.path))
            if self.path == "/api/motors/set_mode/enabled":
                S["mode"] = "enabled"; return self._send({"status": "ok"})
            if self.path == "/api/move/play/wake_up":
                S["moves"] += 1
                def a(): S["mode"] = "enabled"
                threading.Thread(target=finish_move, args=(a,), daemon=True).start()
                return self._send({"uuid": "mock-wake"})
            if self.path == "/api/move/play/goto_sleep":
                S["moves"] += 1
                def b(): S["mode"] = "disabled"
                threading.Thread(target=finish_move, args=(b,), daemon=True).start()
                return self._send({"uuid": "mock-sleep"})
            if self.path.startswith("/api/apps/start-app/"):
                name = self.path.rsplit("/", 1)[1]
                if S["app"] is not None:
                    return self._send({"detail": "An app is already running"}, 400)
                S["app"], S["app_state"] = name, "starting"
                threading.Thread(target=app_running_later, daemon=True).start()
                return self._send({"info": {"name": name, "source_kind": "installed"}, "state": "starting", "error": None})
            if self.path == "/api/apps/stop-current-app":
                if S["app"] is None:
                    return self._send({"detail": "No app is currently running"}, 400)
                time.sleep(1.0)
                S["app"], S["app_state"] = None, None
                # daemon leaves a sleeping robot limp, otherwise returns to init (awake)
                return self._send({"status": "ok"})
            if self.path == "/mock/app_sleep":
                S["mode"] = "disabled"; S["app"], S["app_state"] = None, None
                return self._send({"status": "ok"})
            if self.path == "/mock/app_crash":
                S["app"], S["app_state"] = None, None
                return self._send({"status": "ok"})
        self._send({"detail": "not found"}, 404)

if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8765
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()

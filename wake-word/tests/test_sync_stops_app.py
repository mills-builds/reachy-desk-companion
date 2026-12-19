"""sync(): motors disabled while the conversation app is still running -> listener reports asleep and stops the app."""
import subprocess, sys, time, json, urllib.request
sys.path.insert(0, "src")
from reachy_wake_app.robot import DaemonRobot
PORT = 8767; base = f"http://127.0.0.1:{PORT}"
def post(p):
    return urllib.request.urlopen(urllib.request.Request(base + p, data=b"", method="POST"), timeout=10).read()
def get(p):
    return json.loads(urllib.request.urlopen(base + p, timeout=5).read())
m = subprocess.Popen([sys.executable, "tests/mock_daemon.py", str(PORT)]); time.sleep(1)
try:
    r = DaemonRobot(base)
    print("initial sync:", r.sync(), "app:", r.current_app())
    r.wake(); time.sleep(0.5)
    print("after wake: motors", r.motor_mode(), "app:", r.current_app(), "sync:", r.sync())
    r.wake(); print("second wake (already running) app:", r.current_app())
    # conversation app ran goto_sleep itself but has not exited yet: motors disabled, app still listed running
    post("/api/motors/set_mode/enabled")
    import urllib.request as u
    # simulate: motors disabled while app running
    st = get("/mock/state")
    # use mock endpoint that clears app too? instead disable motors directly via goto_sleep then restart app
    post("/api/move/play/goto_sleep"); time.sleep(2.5)
    print("before sync: motors", r.motor_mode(), "app:", r.current_app())
    print("sync ->", r.sync(), "app after:", r.current_app())
    print("calls:", [p for _, p in get("/mock/state")["calls"]])
finally:
    m.terminate()

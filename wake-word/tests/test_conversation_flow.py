"""End-to-end on the box: scenario WAV (real-time) -> app -> mock daemon with apps endpoints.
Around audio t=58 s the harness simulates the conversation app's own go_to_sleep (motors limp, app exits).
Checks daemon calls, state sync back to asleep, and that the mic queue never builds a backlog."""
import json, subprocess, sys, time, urllib.request, os
PORT = 8766
base = f"http://127.0.0.1:{PORT}"
def post(p):
    urllib.request.urlopen(urllib.request.Request(base + p, data=b"", method="POST"), timeout=5).read()
def get(p):
    return json.loads(urllib.request.urlopen(base + p, timeout=5).read())
mock = subprocess.Popen([sys.executable, "tests/mock_daemon.py", str(PORT)])
time.sleep(1)
logdir = "tests/results/conversation_flow"
subprocess.run(["rm", "-rf", logdir])
cfg = {"daemon_url": base, "log_dir": logdir, "use_shadow": False}
open("/tmp/conv_cfg.json", "w").write(json.dumps(cfg))
env = dict(os.environ, PYTHONPATH="src")
t0 = time.time()
app = subprocess.Popen([sys.executable, "-m", "reachy_wake_app.main", "--wav", "tests/audio/scenario_conversation.wav",
                        "--realtime", "--config", "/tmp/conv_cfg.json"], env=env,
                       stdout=open("tests/results/conversation_flow.stdout", "w"), stderr=subprocess.STDOUT)
marks = []
triggered = False
while app.poll() is None:
    el = time.time() - t0
    if not triggered and el >= 58:
        post("/mock/app_sleep"); triggered = True
        marks.append((round(el, 1), "harness: conversation app go_to_sleep simulated"))
    time.sleep(0.2)
time.sleep(0.5)
st = get("/mock/state")
mock.terminate()
recs = [json.loads(l) for l in open(f"{logdir}/detections.jsonl")]
start_wall = None
print("daemon calls:")
for t, p in st["calls"]:
    print(f"  +{t - t0:6.2f}s {p}")
print("events:")
for r in recs:
    if r["event"] == "detection":
        print(f"  audio {r['audio_time_s']:6.2f} {r['detection']:5} {r['score']:.3f} {r['state_before']}->{r['state_after']} {r['action']} {r['reason']}")
    elif r["event"] in ("action_done", "state_sync", "stats"):
        print(" ", json.dumps(r))
print("marks:", marks)
print("final mock:", {k: st[k] for k in ("mode", "app", "app_state")})

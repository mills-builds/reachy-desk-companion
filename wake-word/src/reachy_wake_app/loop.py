"""Detection loop: audio chunks -> detector -> state machine -> robot, with a JSONL detection log.

The microphone is read in its own thread into a queue, and robot actions (wake_up, start/stop app,
goto_sleep) run in a worker thread. So while the robot moves or the conversation app starts/stops
(several seconds), the mic keeps being drained and detection keeps up with real time.
While an action runs, and during the cooldown after it, detections are logged but ignored.
"""
import json
import logging
import queue
import resource
import threading
import time
from datetime import datetime
from pathlib import Path

log = logging.getLogger("reachy_wake_app")


class DetectionLog:
    def __init__(self, log_dir):
        self.dir = Path(log_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "detections.jsonl"

    def write(self, rec):
        rec = {"time": datetime.now().astimezone().isoformat(timespec="milliseconds"), **rec}
        with open(self.path, "a") as f:
            f.write(json.dumps(rec) + "\n")
        return rec


class _Reader(threading.Thread):
    def __init__(self, source, q, stop_event):
        super().__init__(daemon=True, name="mic-reader")
        self.source, self.q, self.stop_event = source, q, stop_event
        self.error = None

    def run(self):
        try:
            while not self.stop_event.is_set():
                chunk = self.source.read()
                self.q.put(chunk)
                if chunk is None:
                    return
        except Exception as e:  # surface to the main loop
            self.error = e
            self.q.put(None)


class _Actions:
    """Runs robot actions one at a time in a worker thread."""

    def __init__(self, robot, sm):
        self.robot, self.sm = robot, sm
        self.busy = threading.Event()
        self.results = queue.Queue()  # (action, state_before, error, seconds, finished_monotonic)

    def start(self, action, state_before):
        self.busy.set()
        threading.Thread(target=self._run, args=(action, state_before), daemon=True,
                         name=f"action-{action}").start()

    def _run(self, action, state_before):
        t0 = time.monotonic()
        err = None
        try:
            getattr(self.robot, action)()
        except Exception as e:
            err = str(e)
            self.sm.set_state(state_before)
        self.results.put((action, state_before, err, time.monotonic() - t0, time.monotonic()))
        self.busy.clear()


def _timer_lock_active() -> bool:
    """Return True when Reachy has an active countdown timer (suppresses sleep)."""
    try:
        with open("/tmp/reachy_active_timers.json", "r", encoding="utf-8") as fh:
            data = json.load(fh)
        pid = data.get("pid")
        if isinstance(pid, int) and pid > 0:
            try:
                import os as _os
                _os.kill(pid, 0)
            except ProcessLookupError:
                return False
            except PermissionError:
                pass
        now = time.time()
        return any(float(t.get("ends_at", 0)) > now for t in data.get("timers", []) if isinstance(t, dict))
    except Exception:
        return False


def run_loop(source, detector, sm, robot, dlog, stop_event=None, clock=time.monotonic,
             sync_interval_s=2.0, stats_interval_s=60.0, dry_run=False,
             wake_hold_s=1.5, wake_block_after_sleep_s=3.0, threaded_source=True, clip_saver=None):
    """Returns a summary dict. source.read() -> bytes (b"" = nothing yet, None = end)."""
    stop_event = stop_event or threading.Event()
    actions = []
    samples = 0
    t_start = clock()
    last_sync = t_start
    last_stats = t_start
    cpu_start = time.process_time()
    audio_s = 0.0
    pending_wake = None
    wake_block_until_audio = float("-inf")
    max_backlog = 0
    n_det_box = [0]
    act = _Actions(robot, sm)

    q = queue.Queue()
    reader = None
    if threaded_source:
        reader = _Reader(source, q, stop_event)
        reader.start()

    # Wake clips: detection log lines for wake detections wait until the 0.5 s of audio after the
    # detection has arrived, so the record can carry the saved clip path.
    deferred = []  # [(rec, log_level_text)]

    def emit(rec, request_clip=False):
        if clip_saver is not None and request_clip and rec.get("detection") == "wake":
            clip_saver.request(rec, rec["audio_time_s"], rec["score"])
            deferred.append(rec)
            return
        dlog.write(rec)
        log.info("DETECTION %s", json.dumps(rec))

    def flush_clips(force=False):
        if clip_saver is None:
            return
        for rec, path in clip_saver.ready(force=force):
            if path:
                rec["clip"] = path
        if force:
            done = deferred[:]
        else:
            done = [r for r in deferred if not any(p[0] is r for p in clip_saver.pending)]
        for rec in done:
            deferred.remove(rec)
            dlog.write(rec)
            log.info("DETECTION %s", json.dumps(rec))

    def log_ignored(ev, reason):
        kind, name, score, at = ev
        n_det_box[0] += 1
        rec = {"event": "detection", "detection": kind, "model": name, "score": round(score, 3),
               "state_before": sm.state, "action": "ignore", "reason": reason,
               "audio_time_s": round(at, 2), "dry_run": dry_run, "state_after": sm.state}
        emit(rec, request_clip=True)

    def process(ev):
        kind, name, score, at = ev
        n_det_box[0] += 1
        t_det = clock()
        state_before = sm.state
        if act.busy.is_set():
            d_action, reason = "ignore", "ignored_action_in_progress"
        elif kind == "sleep" and state_before == "awake" and _timer_lock_active():
            # Timer sleep-lock: checked BEFORE the state machine commits, so a suppressed sleep
            # leaves the state (and cooldown) unchanged and the listener still knows Reachy is awake.
            d_action, reason = "ignore", "timer_active"
            log.info("Suppressing sleep detection while timer is active")
        else:
            d = sm.handle(kind, t_det)
            d_action, reason = d.action, d.reason
        rec = {"event": "detection", "detection": kind, "model": name, "score": round(score, 3),
               "state_before": state_before, "action": d_action, "reason": reason,
               "audio_time_s": round(at, 2), "dry_run": dry_run}
        if d_action in ("wake", "sleep"):
            act.start(d_action, state_before)
            actions.append((kind, d_action, None))
        rec["state_after"] = sm.state
        emit(rec, request_clip=True)

    def collect_results():
        while True:
            try:
                action, state_before, err, secs, finished = act.results.get_nowait()
            except queue.Empty:
                return
            rec = {"event": "action_done", "action": action, "seconds": round(secs, 2)}
            if err:
                rec["error"] = err
                actions.append((action, action, err))
            else:
                # cooldown counts from the end of the motion / app start-stop
                sm.cooldown_until = max(sm.cooldown_until, clock() + sm.cooldown_s)
            rec["state"] = sm.state
            dlog.write(rec)
            log.info("ACTION %s", json.dumps(rec))

    ended = False
    while not stop_event.is_set() and not ended:
        if threaded_source:
            try:
                chunk = q.get(timeout=0.2)
            except queue.Empty:
                chunk = b""
            backlog = q.qsize()
            max_backlog = max(max_backlog, backlog)
        else:
            chunk = source.read()
        if chunk is None:
            ended = True
            if reader is not None and reader.error:
                log.error("audio reader failed: %s", reader.error)
            chunk = b""
            if not threaded_source:
                break
        collect_results()
        flush_clips()
        now = clock()
        # keep state in sync with the robot (antenna touch, dashboard, conversation app sleep/timeout)
        if (sync_interval_s and now - last_sync >= sync_interval_s and not act.busy.is_set()
                and now >= sm.cooldown_until):
            sync = getattr(robot, "sync", None)
            rs = sync() if sync else robot.robot_state()
            if rs is not None and rs != sm.state:
                log.info("state sync: %s -> %s (from robot motor mode)", sm.state, rs)
                dlog.write({"event": "state_sync", "from": sm.state, "to": rs})
                sm.set_state(rs)
            last_sync = now
        if chunk:
            if clip_saver is not None:
                clip_saver.add_audio(chunk)
            samples += len(chunk) // 2
            audio_s = samples / 16000
            events = [(k, n, s, audio_s) for k, n, s in detector.feed(chunk)]
            # Cross-wake guard: a sleep phrase sometimes also triggers the wake model. A wake is held for
            # wake_hold_s of audio; if a sleep detection arrives meanwhile, the wake is dropped. After any
            # sleep detection (acted or not), wakes are ignored for wake_block_after_sleep_s.
            sleep_in_chunk = any(e[0] == "sleep" for e in events)
            if pending_wake is not None and audio_s - pending_wake[3] >= wake_hold_s and not sleep_in_chunk:
                process(pending_wake)
                pending_wake = None
            for ev in events:
                kind, _, _, at = ev
                if kind == "sleep":
                    if pending_wake is not None:
                        log_ignored(pending_wake, "ignored_wake_near_sleep")
                        pending_wake = None
                    process(ev)
                    wake_block_until_audio = at + wake_block_after_sleep_s
                else:
                    if at < wake_block_until_audio:
                        log_ignored(ev, "ignored_wake_after_sleep")
                    elif pending_wake is None:
                        pending_wake = ev
        if stats_interval_s and now - last_stats >= stats_interval_s:
            cpu = time.process_time() - cpu_start
            rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
            s = {"event": "stats", "audio_s": round(audio_s, 1), "cpu_s": round(cpu, 1),
                 "cpu_per_audio_s": round(cpu / max(audio_s, 1e-6), 3), "peak_rss_mb": round(rss, 1),
                 "state": sm.state, "max_backlog_chunks": max_backlog}
            dlog.write(s)
            log.info("STATS %s", json.dumps(s))
            last_stats = now
            max_backlog = 0
    # drain: finish a held wake and wait for a running action
    if pending_wake is not None:
        process(pending_wake)
        pending_wake = None
    deadline = time.monotonic() + 60
    while act.busy.is_set() and time.monotonic() < deadline:
        time.sleep(0.05)
    collect_results()
    flush_clips(force=True)
    cpu = time.process_time() - cpu_start
    return {"detections": n_det_box[0], "actions": actions, "audio_s": round(audio_s, 2), "cpu_s": round(cpu, 2),
            "cpu_per_audio_s": round(cpu / max(audio_s, 1e-6), 3),
            "peak_rss_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1),
            "final_state": sm.state, "wall_s": round(clock() - t_start, 2)}

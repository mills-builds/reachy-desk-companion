"""Entry point. The daemon runs apps as: python -u -m reachy_wake_app.main

Runs standalone (no ReachyMini SDK media connection), so the camera is never opened. It controls the
robot only through the local daemon REST API on 127.0.0.1:8000.
"""
import argparse
import json
import logging
import signal
import sys
import threading

from . import __version__
from .config import load_config


def build_parser():
    p = argparse.ArgumentParser(description="Hey Reachy wake / go-to-sleep listener")
    p.add_argument("--config", help="JSON config file")
    p.add_argument("--wav", help="test mode: read this 16 kHz WAV instead of the microphone")
    p.add_argument("--realtime", action="store_true", help="with --wav: feed at real-time speed")
    p.add_argument("--mock-robot", action="store_true", help="test mode: do not contact the daemon")
    p.add_argument("--mock-initial", default="asleep", choices=["asleep", "awake"])
    p.add_argument("--dry-run", action="store_true", help="detect and log, never move the robot")
    p.add_argument("--source", choices=["auto", "gst", "arecord", "sdk"])
    p.add_argument("--log-dir")
    p.add_argument("--print-config", action="store_true")
    p.add_argument("--check", action="store_true", help="load models and exit (install check)")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        stream=sys.stdout)
    log = logging.getLogger("reachy_wake_app")
    cfg = load_config(args.config, audio_source=args.source, log_dir=args.log_dir,
                      dry_run=True if args.dry_run else None)
    if args.print_config:
        print(json.dumps(cfg.to_dict(), indent=2))
        return 0

    from .detector import Detector
    from .state_machine import WakeSleepStateMachine
    from .loop import DetectionLog, run_loop
    from . import robot as R

    detector = Detector(cfg.wake_threshold, cfg.sleep_threshold, cfg.wake_shadow_threshold, cfg.use_shadow)
    if args.check:
        print(f"reachy_wake_app {__version__}: models loaded OK")
        return 0

    if args.mock_robot or (args.wav and args.mock_robot):
        robot = R.DryRunRobot(None, args.mock_initial)
        initial = args.mock_initial
    else:
        daemon = R.DaemonRobot(cfg.daemon_url, cfg.wake_enables_motors,
                               conversation_app=cfg.conversation_app, parallel_app_start=cfg.parallel_app_start)
        robot = R.DryRunRobot(daemon) if cfg.dry_run else daemon
        rs = daemon.robot_state()
        initial = cfg.initial_state if cfg.initial_state in ("asleep", "awake") else (rs or "asleep")

    sm = WakeSleepStateMachine(initial, cfg.cooldown_s)
    dlog = DetectionLog(cfg.log_dir)
    clip_saver = None
    if cfg.save_wake_clips:
        from .clips import WakeClipSaver
        clip_saver = WakeClipSaver(cfg.wake_clips_dir, cfg.wake_clips_max)

    if args.wav:
        from .audio import WavSource
        source, kind = WavSource(args.wav, cfg.mic_channel, cfg.chunk_ms, args.realtime), "wav"
    else:
        from .audio import open_mic
        source, kind = open_mic(cfg.audio_source, cfg.mic_device, cfg.mic_channel, cfg.chunk_ms)

    stop = threading.Event()

    def _stop(*_):
        log.info("stop requested")
        stop.set()
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    log.info("reachy_wake_app %s started: source=%s initial_state=%s dry_run=%s thresholds wake>=%.2f or shadow>=%.2f, sleep>=%.2f",
             __version__, kind, initial, cfg.dry_run, cfg.wake_threshold, cfg.wake_shadow_threshold, cfg.sleep_threshold)
    dlog.write({"event": "start", "version": __version__, "source": kind, "initial_state": initial,
                "dry_run": cfg.dry_run})
    try:
        summary = run_loop(source, detector, sm, robot, dlog, stop,
                           sync_interval_s=0 if (args.mock_robot) else cfg.sync_interval_s,
                           stats_interval_s=cfg.stats_interval_s, dry_run=cfg.dry_run,
                           wake_hold_s=cfg.wake_hold_s, wake_block_after_sleep_s=cfg.wake_block_after_sleep_s,
                           clip_saver=clip_saver)
    finally:
        source.close()
    dlog.write({"event": "stop", **summary})
    log.info("stopped: %s", json.dumps(summary))
    if args.wav:
        print(json.dumps(summary))
    return 0


class ReachyWakeApp:
    """ReachyMiniApp-compatible wrapper (entry point reachy_mini_apps). Does not use the SDK media
    connection, so the camera stream is not opened."""

    custom_app_url = None
    dont_start_webserver = True

    def __init__(self, running_on_wireless: bool = False) -> None:
        self.stop_event = threading.Event()

    def wrapped_run(self, *a, **k):
        return main([])

    def run(self, reachy_mini, stop_event):
        return main([])

    def stop(self):
        self.stop_event.set()


if __name__ == "__main__":
    sys.exit(main())

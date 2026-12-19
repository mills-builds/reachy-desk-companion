"""Configuration: defaults, optional JSON override file, environment overrides."""
import json
import os
from dataclasses import dataclass, asdict, fields
from pathlib import Path

PKG = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATHS = (
    "/etc/reachy_wake_app/config.json",
    str(Path.home() / ".config" / "reachy_wake_app" / "config.json"),
)


@dataclass
class Config:
    # detection
    wake_threshold: float = 0.5          # continuous hey_reachy model
    wake_shadow_threshold: float = 0.8   # shadow rescoring (wake if base >= 0.5 OR shadow >= 0.8)
    use_shadow: bool = False             # shadow costs ~1.65 CPU-s/s on the CM4 (live test Dec 15); off by default
    sleep_threshold: float = 0.5         # sleep_reachy_v2
    # state machine
    initial_state: str = "auto"          # auto = read motor mode from the daemon; or "asleep"/"awake"
    cooldown_s: float = 3.0              # ignore all detections this long after an action
    wake_hold_s: float = 1.5             # hold a wake this long (audio time); dropped if a sleep detection comes meanwhile
    wake_block_after_sleep_s: float = 3.0  # after any sleep detection, ignore wakes this long
    sync_interval_s: float = 2.0         # re-read robot motor mode (antenna touch / dashboard can change it)
    # audio
    audio_source: str = "auto"           # auto | gst | arecord | sdk
    mic_device: str = "reachymini_audio_src"   # ALSA dsnoop device from the Wireless ~/.asoundrc
    mic_channel: int = 0                 # channel 0 = XVF3800 processed output (assumption, verify on robot)
    chunk_ms: int = 80
    # robot
    daemon_url: str = "http://127.0.0.1:8000"
    dry_run: bool = False                # detect and log, never move the robot
    wake_enables_motors: bool = True     # motors are limp after goto_sleep; enable before wake_up
    conversation_app: str = "reachy_mini_conversation_app"  # started after wake, stopped before sleep; "" = off
    parallel_app_start: bool = False     # True = start the app during wake_up (risk: app runs its own wake_up)
    # logging
    log_dir: str = str(Path.home() / "reachy_wake_app" / "logs")
    stats_interval_s: float = 60.0
    # wake clips (stay on the robot; never uploaded)
    save_wake_clips: bool = True             # save the 2 s of audio around each wake detection as a WAV
    wake_clips_dir: str = str(Path.home() / "reachy_wake_app" / "clips")
    wake_clips_max: int = 200                # keep at most this many clips (oldest deleted first)

    def to_dict(self):
        return asdict(self)


def load_config(path: str | None = None, **overrides) -> Config:
    cfg = Config()
    candidates = [path] if path else [os.environ.get("REACHY_WAKE_CONFIG")] + list(DEFAULT_CONFIG_PATHS)
    for c in candidates:
        if c and Path(c).is_file():
            data = json.loads(Path(c).read_text())
            names = {f.name for f in fields(Config)}
            for k, v in data.items():
                if k in names:
                    setattr(cfg, k, v)
            cfg._loaded_from = c  # type: ignore[attr-defined]
            break
    for k, v in overrides.items():
        if v is not None and hasattr(cfg, k):
            setattr(cfg, k, v)
    return cfg

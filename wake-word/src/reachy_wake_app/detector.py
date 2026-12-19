"""Detector: hey_reachy (with shadow rescoring) + sleep_reachy_v2, both offline ONNX."""
from pathlib import Path

import numpy as np

from .oww_runner import WakeRunner

MODELS = Path(__file__).resolve().parent / "models"
WAKE_MODEL = MODELS / "hey_reachy.onnx"
SLEEP_MODEL = MODELS / "sleep_reachy_v2.onnx"
WAKE_KEY = "hey_reachy"
SLEEP_KEY = "sleep_reachy_v2"


class Detector:
    """feed(int16 mono 16 kHz) -> [("wake"|"sleep", model_name, score), ...]"""

    def __init__(self, wake_threshold=0.5, sleep_threshold=0.5, shadow_threshold=0.8, use_shadow=True):
        for p in (WAKE_MODEL, SLEEP_MODEL):
            if not p.is_file():
                raise FileNotFoundError(p)
        self.wake = WakeRunner([str(WAKE_MODEL)], threshold=wake_threshold,
                               shadow_model=str(WAKE_MODEL) if use_shadow else None,
                               shadow_threshold=shadow_threshold, shadow_name=WAKE_KEY)
        self.sleep = WakeRunner([str(SLEEP_MODEL)], threshold=sleep_threshold)

    def feed(self, pcm):
        x = np.frombuffer(pcm, dtype="<i2") if isinstance(pcm, (bytes, bytearray)) else np.asarray(pcm, dtype=np.int16)
        out = []
        for name, score in self.wake.feed(x):
            out.append(("wake", name, float(score)))
        for name, score in self.sleep.feed(x):
            out.append(("sleep", name, float(score)))
        return out

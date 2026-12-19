# Copied from /workspace/reachy/wake_runner/oww_runner.py (Dec 14, 2026); only the imports were changed to package-relative.
"""oww_runner.py: openWakeWord detector wrapper for the on-robot wake/sleep loop.

Policy (Dec 14, 2026):
- The detector is never reset between utterances. It runs continuously on the mic stream.
- It is reset only after a detection fires (re-arm), so the same utterance is not reported twice.
- Optional low-level noise warm-up (--warmup) feeds 1 s of quiet noise after a reset. In the
  continuous-stream test it did not change hey_reachy's miss rate, so it is off by default.

Shadow rescoring (added Dec 14, 2026, optional, shadow_model=...):
- hey_reachy misses ~7% of phrases in a continuous stream because >=0.5 s of quiet room audio before the
  phrase, and the 80 ms frame alignment, depress the score. From a fresh start near the phrase onset the
  same clips score high (wake_stream_fix/diag_context.log, diag_align.log).
- At each energy onset (speech starts), fresh openWakeWord instances ("shadows") re-score the audio from
  0.1 s before the onset at 4 frame alignments (0/20/40/60 ms). Each shadow runs for 22 frames (~1.8 s).
- Wake if the continuous model >= threshold (0.5) OR any shadow >= shadow_threshold (0.8).
  Stream test: misses 7.0% -> 0.2%; background false accepts unchanged at 2.14/h (wake_stream_fix/).
- Shadow hits are reported as (shadow_name, score), e.g. ("hey_reachy", 0.91).

Usage inside the robot loop:
    det = WakeRunner([".../hey_reachy.onnx", ".../go_to_sleep_reachy.onnx"], threshold=0.5,
                     shadow_model=".../hey_reachy.onnx")
    for frame in frames_of_1280_samples:
        for name, score in det.feed(frame):
            ...  # name is the model that fired
"""
import numpy as np
# Memory (Dec 14, 2026): share one ONNX session per model file and disable the CPU memory arena, so the
# shadow instances cost little memory. Scores are identical to the default sessions (score_check logs).
from . import lean_sessions
lean_sessions.enable()
from openwakeword.model import Model  # vendored openWakeWord 0.6.0 (see __init__.py)

WARMUP_RMS = 60  # int16 units, about -55 dBFS
HOP = 320  # 20 ms energy hop for onset detection


class ShadowRescorer:
    """Streaming version of wake_stream_fix/shadow_eval.py (same onset rule, same shadow scoring)."""

    def __init__(self, model_path, aligns=(0, 320, 640, 960), pre=1600, max_frames=22,
                 ratio=4.0, floor_db=-60, min_gap_s=0.4, max_groups=4):
        self.aligns = tuple(aligns)
        self.pre = pre
        self.max_frames = max_frames
        self.ratio = ratio
        self.floor_min = 32767 * 10 ** (floor_db / 20)
        self.min_gap = int(min_gap_s * 16000)
        self.max_groups = max_groups
        self.models = [[Model(wakeword_models=[model_path], inference_framework="onnx") for _ in aligns]
                       for _ in range(max_groups)]
        self.key = list(self.models[0][0].models.keys())[0]
        self.groups = []  # active shadow groups
        self.free = list(range(max_groups))
        # audio history with absolute sample positions
        self.hist = np.zeros(0, dtype=np.int16)
        self.hist_start = 0  # absolute position of hist[0]
        self.abs_end = 0
        self.hop_buf = np.zeros(0, dtype=np.int16)
        self.rms_hist = []  # recent hop RMS values (last 50)
        self.prev_rms = None
        self.hop_index = 0
        self.last_onset = -10 ** 9

    def _onset_check(self, hop_samples, hop_abs):
        rms = float(np.sqrt(np.mean(hop_samples.astype(np.float32) ** 2)) + 1e-3)
        floor = max(float(np.median(self.rms_hist)) if self.rms_hist else self.floor_min, self.floor_min)
        onset = False
        if rms > self.ratio * floor and rms > 4 * self.floor_min and hop_abs - self.last_onset > self.min_gap:
            if self.prev_rms is None or self.prev_rms <= self.ratio * floor:
                onset = True
                self.last_onset = hop_abs
        self.rms_hist.append(rms)
        if len(self.rms_hist) > 50:
            self.rms_hist.pop(0)
        self.prev_rms = rms
        return onset

    def _start(self, onset_abs):
        if not self.free:  # too many concurrent shadows: drop the oldest
            g = self.groups.pop(0)
            self.free.append(g["slot"])
        slot = self.free.pop(0)
        for m in self.models[slot]:
            m.reset()
        start0 = max(self.hist_start, onset_abs - self.pre)
        self.groups.append(dict(slot=slot, pos=[start0 + a for a in self.aligns], frames=[0] * len(self.aligns),
                                onset=onset_abs))

    def _run_groups(self):
        best = 0.0
        keep = []
        for g in self.groups:
            done = True
            for j, m in enumerate(self.models[g["slot"]]):
                while g["frames"][j] < self.max_frames and g["pos"][j] + 1280 <= self.abs_end:
                    x = self.hist[g["pos"][j] - self.hist_start: g["pos"][j] - self.hist_start + 1280]
                    s = float(m.predict(x)[self.key])
                    best = max(best, s)
                    g["pos"][j] += 1280
                    g["frames"][j] += 1
                if g["frames"][j] < self.max_frames:
                    done = False
            if done:
                self.free.append(g["slot"])
            else:
                keep.append(g)
        self.groups = keep
        return best

    def clear(self):
        for g in self.groups:
            self.free.append(g["slot"])
        self.groups = []

    def feed(self, x):
        """x: int16 samples just received. Returns the best shadow score produced by this audio."""
        self.hist = np.concatenate([self.hist, x])
        self.abs_end += len(x)
        self.hop_buf = np.concatenate([self.hop_buf, x])
        while len(self.hop_buf) >= HOP:
            hop, self.hop_buf = self.hop_buf[:HOP], self.hop_buf[HOP:]
            hop_abs = self.hop_index * HOP
            self.hop_index += 1
            if self._onset_check(hop, hop_abs):
                self._start(hop_abs)
        best = self._run_groups()
        # trim history: keep enough for the earliest active shadow position
        keep_from = min([p for g in self.groups for p in g["pos"]] + [self.abs_end - 16000 * 2])
        if keep_from > self.hist_start:
            self.hist = self.hist[keep_from - self.hist_start:]
            self.hist_start = keep_from
        return best


class WakeRunner:
    def __init__(self, model_paths, threshold=0.5, warmup=False, seed=0, drop_pending_on_rearm=False,
                 shadow_model=None, shadow_threshold=0.8, shadow_name=None):
        self.model = Model(wakeword_models=list(model_paths), inference_framework="onnx")
        self.threshold = threshold
        self.warmup = warmup
        self.rng = np.random.default_rng(seed)
        self.drop_pending_on_rearm = drop_pending_on_rearm
        self.hot = {k: False for k in self.model.models}
        self.buf = np.zeros(0, dtype=np.int16)
        self.shadow = ShadowRescorer(shadow_model) if shadow_model else None
        self.shadow_threshold = shadow_threshold
        if shadow_model:
            self.shadow_name = shadow_name or shadow_model.split("/")[-1].replace(".onnx", "")
        self.shadow_hot = False
        if warmup:
            self._warm(2.0)

    def _warm(self, seconds):
        w = self.rng.normal(0, WARMUP_RMS, int(seconds * 16000)).astype(np.int16)
        for i in range(0, len(w) - 1280, 1280):
            self.model.predict(w[i:i + 1280])

    def rearm(self, clear_pending=True):
        """Call after handling a detection: reset once, then warm up if enabled.
        clear_pending=False keeps audio already buffered but not yet scored, so no audio is dropped."""
        self.model.reset()
        if clear_pending:
            self.buf = np.zeros(0, dtype=np.int16)
        for k in self.hot:
            self.hot[k] = False
        if self.shadow:
            self.shadow.clear()
            self.shadow_hot = False
        if self.warmup:
            self._warm(1.0)

    def feed(self, pcm):
        """pcm: int16 samples (ndarray or bytes). Returns [(model_name, score), ...] for new detections."""
        x = np.frombuffer(pcm, dtype="<i2") if isinstance(pcm, (bytes, bytearray)) else np.asarray(pcm, dtype=np.int16)
        self.buf = np.concatenate([self.buf, x])
        hits = []
        fired = False
        while len(self.buf) >= 1280:
            frame, self.buf = self.buf[:1280], self.buf[1280:]
            scores = self.model.predict(frame)
            for k, s in scores.items():
                if s >= self.threshold and not self.hot[k]:
                    hits.append((k, round(float(s), 3)))
                    self.hot[k] = True
                    fired = True
                elif s < self.threshold * 0.6:
                    self.hot[k] = False
            if self.shadow:
                ss = self.shadow.feed(frame)
                if ss >= self.shadow_threshold and not self.shadow_hot:
                    self.shadow_hot = True
                    if not any(k == self.shadow_name for k, _ in hits) and not self.hot.get(self.shadow_name):
                        hits.append((self.shadow_name, round(float(ss), 3)))
                        fired = True
                elif ss < self.shadow_threshold * 0.6:
                    self.shadow_hot = False
            if fired:
                self.rearm(clear_pending=self.drop_pending_on_rearm)
                if self.drop_pending_on_rearm:
                    break
        return hits

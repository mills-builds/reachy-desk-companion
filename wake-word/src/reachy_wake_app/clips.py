"""Wake clips: keep the last few seconds of mic audio in memory and save the 2 s around each
wake detection as a 16 kHz mono WAV in ~/reachy_wake_app/clips/, keeping only the newest
max_clips files. Clips are written locally only and never leave the robot.

The detection time is the end of the audio chunk in which the wake model fired, which is at or
just after the end of the wake phrase. The clip therefore covers [t - 1.5 s, t + 0.5 s]: mostly
the phrase itself plus a little after it. Saving waits until the 0.5 s after the detection has
arrived (about 6 chunks of 80 ms), so the detection log line is written a fraction of a second late.
"""
import logging
import wave
from collections import deque
from datetime import datetime
from pathlib import Path

log = logging.getLogger("reachy_wake_app")

RATE = 16000


class WakeClipSaver:
    def __init__(self, clips_dir, max_clips=200, clip_s=2.0, before_s=1.5, rate=RATE):
        self.dir = Path(clips_dir).expanduser()
        self.max_clips = int(max_clips)
        self.rate = rate
        self.clip_n = int(round(clip_s * rate))
        self.before_n = int(round(before_s * rate))
        # ring keeps enough history for a wake held by the cross-wake guard (wake_hold_s, default 1.5 s)
        # plus the 1.5 s before the detection, with margin
        self.keep_n = self.before_n + self.clip_n + 6 * rate
        self.ring = bytearray()
        self.ring_start = 0   # absolute sample index of ring[0]
        self.total = 0        # absolute samples received
        self.pending = deque()  # (rec, det_sample, path)
        self.seq = 0

    def add_audio(self, chunk: bytes) -> None:
        self.ring.extend(chunk)
        self.total += len(chunk) // 2
        extra = len(self.ring) // 2 - self.keep_n
        if extra > 0:
            del self.ring[: extra * 2]
            self.ring_start += extra

    def request(self, rec: dict, det_audio_s: float, score: float) -> None:
        """Queue a clip for this wake detection; rec gets "clip" once the clip is written."""
        self.seq += 1
        stamp = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S-%f")[:-3]
        path = self.dir / f"wake_{stamp}_{score:.3f}_{self.seq:03d}.wav"
        det = int(round(det_audio_s * self.rate))
        self.pending.append((rec, det, path))

    def ready(self, force: bool = False):
        """Write clips whose audio is complete. Returns [(rec, path_or_None)] for finished requests."""
        done = []
        while self.pending:
            rec, det, path = self.pending[0]
            end = det - self.before_n + self.clip_n
            if not force and self.total < end:
                break
            self.pending.popleft()
            done.append((rec, self._write(det, path)))
        return done

    def _write(self, det: int, path: Path):
        start = det - self.before_n
        end = start + self.clip_n
        lo = max(start, self.ring_start, 0)
        hi = min(end, self.total)
        if hi <= lo:
            log.warning("wake clip skipped: audio no longer buffered")
            return None
        data = bytes(self.ring[(lo - self.ring_start) * 2:(hi - self.ring_start) * 2])
        # pad with silence if the detection came near the start of the stream
        pad_front = b"\x00\x00" * (lo - start) if lo > start else b""
        pad_back = b"\x00\x00" * (end - hi) if hi < end else b""
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".wav.part")
            with wave.open(str(tmp), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(self.rate)
                w.writeframes(pad_front + data + pad_back)
            tmp.replace(path)
            self.prune()
            return str(path)
        except OSError as e:
            log.warning("could not save wake clip %s: %s", path, e)
            return None

    def prune(self) -> None:
        files = sorted(self.dir.glob("wake_*.wav"), key=lambda p: p.name)
        for p in files[: max(0, len(files) - self.max_clips)]:
            try:
                p.unlink()
            except OSError:
                pass

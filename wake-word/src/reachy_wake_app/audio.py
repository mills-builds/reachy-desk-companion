"""Microphone sources. All return mono int16 16 kHz chunks (bytes) or None at end of stream.

gst / arecord read the ALSA dsnoop device "reachymini_audio_src" that the Wireless daemon writes to
~/.asoundrc (stereo, 16 kHz). dsnoop allows several readers, so the daemon keeps the mic open.
Neither path touches the camera. Audio is processed in memory and never written to disk or sent anywhere.
"""
import logging
import shutil
import subprocess
import time
import wave

import numpy as np

log = logging.getLogger("reachy_wake_app.audio")
RATE = 16000


def _pick_channel(interleaved: np.ndarray, channels: int, channel: int) -> np.ndarray:
    if channels <= 1:
        return interleaved
    return interleaved.reshape(-1, channels)[:, min(channel, channels - 1)]


class GstSource:
    """GStreamer alsasrc on the dsnoop device (PyGObject ships with reachy_mini on Linux)."""

    def __init__(self, device="reachymini_audio_src", channel=0, chunk_ms=80):
        import gi
        gi.require_version("Gst", "1.0")
        from gi.repository import Gst
        self.Gst = Gst
        Gst.init(None)
        self.channels = 2
        desc = (f'alsasrc device="{device}" ! audio/x-raw,format=S16LE,rate={RATE},channels=2 '
                f'! appsink name=sink drop=false max-buffers=400 sync=false')
        self.pipe = Gst.parse_launch(desc)
        self.sink = self.pipe.get_by_name("sink")
        self.channel = channel
        if self.pipe.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise RuntimeError(f"GStreamer could not open ALSA device {device}")
        # confirm the pipeline really starts (device busy / missing -> ERROR on the bus)
        ret, _, _ = self.pipe.get_state(3 * Gst.SECOND)
        msg = self.pipe.get_bus().pop_filtered(Gst.MessageType.ERROR)
        if msg is not None:
            err, dbg = msg.parse_error()
            self.close()
            raise RuntimeError(f"GStreamer error opening {device}: {err} {dbg}")

    def read(self):
        sample = self.sink.emit("try-pull-sample", 2 * self.Gst.SECOND)
        if sample is None:
            return b""
        buf = sample.get_buffer()
        data = buf.extract_dup(0, buf.get_size())
        x = np.frombuffer(data, dtype="<i2")
        return _pick_channel(x, self.channels, self.channel).astype("<i2").tobytes()

    def close(self):
        try:
            self.pipe.set_state(self.Gst.State.NULL)
        except Exception:
            pass


class ArecordSource:
    def __init__(self, device="reachymini_audio_src", channel=0, chunk_ms=80):
        if not shutil.which("arecord"):
            raise RuntimeError("arecord not found")
        self.channels = 2
        self.channel = channel
        self.chunk_bytes = int(RATE * chunk_ms / 1000) * 2 * self.channels
        self.proc = subprocess.Popen(
            ["arecord", "-q", "-D", device, "-f", "S16_LE", "-r", str(RATE), "-c", "2", "-t", "raw"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        time.sleep(0.3)
        if self.proc.poll() is not None:
            raise RuntimeError(f"arecord failed: {self.proc.stderr.read().decode(errors='ignore')}")

    def read(self):
        data = self.proc.stdout.read(self.chunk_bytes)
        if not data:
            return b""
        x = np.frombuffer(data[: len(data) // 2 * 2], dtype="<i2")
        return _pick_channel(x, self.channels, self.channel).astype("<i2").tobytes()

    def close(self):
        self.proc.kill()


class SdkSource:
    """Reachy Mini SDK media (start_recording / get_audio_sample). Note: the SDK's default media
    backend also opens the camera stream reader; kept only as a fallback."""

    def __init__(self, channel=0, chunk_ms=80):
        from reachy_mini import ReachyMini
        self.mini = ReachyMini(connection_mode="localhost_only")
        self.media = self.mini.media
        self.media.start_recording()
        self.channel = channel

    def read(self):
        s = self.media.get_audio_sample()
        if s is None or len(s) == 0:
            time.sleep(0.01)
            return b""
        mono = s[:, self.channel] if s.ndim == 2 else s
        return (np.clip(mono, -1.0, 1.0) * 32767).astype("<i2").tobytes()

    def close(self):
        try:
            self.media.stop_recording()
            self.mini.__exit__(None, None, None)
        except Exception:
            pass


class WavSource:
    """Test source: 16 kHz 16-bit WAV (mono, or multi-channel -> mic_channel), fed in chunk_ms pieces."""

    def __init__(self, path, channel=0, chunk_ms=80, realtime=False, tail_s=1.5):
        w = wave.open(str(path), "rb")
        assert w.getsampwidth() == 2, "need 16-bit WAV"
        sr, ch = w.getframerate(), w.getnchannels()
        x = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
        w.close()
        x = _pick_channel(x, ch, channel)
        if sr != RATE:
            n = int(round(len(x) * RATE / sr))
            x = np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x.astype(np.float32)).astype(np.int16)
        self.data = np.concatenate([x, np.zeros(int(tail_s * RATE), np.int16)]).astype("<i2").tobytes()
        self.pos = 0
        self.step = int(RATE * chunk_ms / 1000) * 2
        self.realtime = realtime
        self.chunk_s = chunk_ms / 1000

    def read(self):
        if self.pos >= len(self.data):
            return None
        out = self.data[self.pos:self.pos + self.step]
        self.pos += self.step
        if self.realtime:
            time.sleep(self.chunk_s)
        return out

    def close(self):
        pass


def open_mic(kind="auto", device="reachymini_audio_src", channel=0, chunk_ms=80):
    order = ["gst", "arecord"] if kind == "auto" else [kind]
    errors = []
    for k in order:
        try:
            src = {"gst": GstSource, "arecord": ArecordSource, "sdk": SdkSource}[k](device, channel, chunk_ms)                 if k != "sdk" else SdkSource(channel, chunk_ms)
            log.info("microphone source: %s (%s, channel %d)", k, device, channel)
            return src, k
        except Exception as e:
            errors.append(f"{k}: {e}")
            log.warning("microphone source %s unavailable: %s", k, e)
    raise RuntimeError("no microphone source available: " + "; ".join(errors))

#!/usr/bin/env python3
"""gemini_bridge: lets reachy_mini_conversation_app 1.3.1 talk to Gemini Live without modifying the app.

The app (1.3.1) only has the Hugging Face realtime backend, which is an OpenAI Realtime
protocol client (huggingface_realtime.py: "Realtime stream handler for the Hugging Face
OpenAI-compatible endpoint", built with the OpenAI SDK's AsyncOpenAI(...).realtime.connect()).
Point the app at this bridge:

    HF_REALTIME_CONNECTION_MODE=local
    HF_REALTIME_WS_URL=ws://127.0.0.1:8765/v1/realtime

App side (OpenAI Realtime events)            Gemini Live side (google-genai, api_version v1beta)
  session.update (instructions, tools, voice)  LiveConnectConfig at connect; send_context_update for later changes
  input_audio_buffer.append (PCM16 mono)       send_realtime_input(audio=..., 16 kHz) (resampled if mic rate differs)
  conversation.item.create input_text          send_client_content(turn_complete=True)
  conversation.item.create function_call_output send_tool_response(...)
  response.create                              (Gemini answers tool results itself; no-op unless text was injected)
  response.cancel                              drop the rest of the current model turn
  <- session.created / session.updated
  <- input_audio_buffer.speech_started         server_content.interrupted (barge-in) -> app stops playback
  <- conversation.item.input_audio_transcription.completed   server_content.input_transcription
  <- response.created / response.output_audio.delta (16 kHz) / response.output_audio_transcript.*
  <- response.output_audio.done / response.done              server_content.turn_complete
  <- response.function_call_arguments.done     tool_call.function_calls

Audio: the app plays output at the rate it believes the backend uses. HF local mode uses 16 kHz
("native 16 kHz mode", huggingface_realtime.py _native_rate_audio_pcm), so Gemini's 24 kHz output is
resampled to 16 kHz. Input from the app is assumed 16 kHz unless BRIDGE_APP_INPUT_RATE says otherwise.

Config (environment, then ~/.config/reachy_brains/env):
  GEMINI_API_KEY (required), GEMINI_MODEL (gemini-4-live), GEMINI_VOICE (Charon),
  BRIDGE_HOST (127.0.0.1), BRIDGE_PORT (8765), BRIDGE_APP_INPUT_RATE (16000), BRIDGE_APP_OUTPUT_RATE (16000),
  BRIDGE_GEMINI_THINKING (optional MINIMAL/LOW/MEDIUM/HIGH), REACHY_BRAINS_USAGE_LOG (~/reachy_brains/usage.jsonl)
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import sys
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any

import numpy as np
import websockets

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "usage"))
sys.path.insert(0, str(HERE))
from gemini_usage_log import GeminiSessionLog  # noqa: E402

logger = logging.getLogger("gemini_bridge")

GEMINI_INPUT_RATE = 16000
GEMINI_OUTPUT_RATE = 24000
CAMERA_IMAGE_WAIT_S = float(os.environ.get("BRIDGE_CAMERA_IMAGE_WAIT_S", "3.0"))

# Park-on-pause configuration (optional voice pause/resume)
BUILD_ACTIVE_S = 0.0
# Build-mode pause/park tuning (only used if build mode is activated).
WAKE_LOG_FRESH_S = 90.0          # wake log older than this => wake app not listening
PARK_MAX_WAIT_S = 20.0           # park anyway this long after the gate opened without a cue
PARK_KEEPALIVE_S = 15.0          # keepalive cadence while parked
RESUME_CONNECT_TIMEOUT_S = 15.0  # max time to reconnect Gemini on wake
MAX_RESUME_FAILURES = 3          # stop keepalive after this many failed resumes
BUILD_WAIT_CUE = "I'll pause here. Say hey Reachy when you're ready to continue."
CUE_WORDS = ("pause", "hey reachy", "ready", "continue", "wait")
ACK_WORDS = {"ok", "okay", "k", "thanks", "thank", "you", "got", "it", "sure", "cool", "great", "yep", "yeah", "yes",
             "alright", "all", "right", "will", "do", "on", "sounds", "good", "perfect", "nice", "hey", "reachy", "cheers"}


def decode_input_image(part: dict[str, Any]) -> tuple[str, bytes] | None:
    """Return (mime, bytes) for an OpenAI Realtime input_image content part, else None.

    The conversation app sends {"type": "input_image", "image_url": "data:image/jpeg;base64,..."}
    (huggingface_realtime.py 1175-1186).
    """
    if part.get("type") != "input_image":
        return None
    url = part.get("image_url")
    if isinstance(url, dict):
        url = url.get("url")
    if not isinstance(url, str) or not url.startswith("data:") or "," not in url:
        logger.warning("input_image without a data: URL; ignored")
        return None
    header, b64 = url.split(",", 1)
    mime = header[5:].split(";", 1)[0] or "image/jpeg"
    try:
        return mime, base64.b64decode(b64)
    except Exception:  # noqa: BLE001
        logger.warning("input_image base64 could not be decoded; ignored")
        return None
ENV_FILE = "~/.config/reachy_brains/env"


def _read_env_file() -> dict[str, str]:
    path = Path(os.environ.get("REACHY_BRAINS_ENV_FILE") or ENV_FILE).expanduser()
    values: dict[str, str] = {}
    try:
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[7:]
            k, _, v = line.partition("=")
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            values[k.strip()] = v
    except OSError:
        pass
    return values


def setting(name: str, default: str | None = None) -> str | None:
    v = os.environ.get(name)
    if v and v.strip():
        return v.strip()
    v = _read_env_file().get(name)
    return v.strip() if v and v.strip() else default


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) from a JPEG's SOF marker, or None."""
    if len(data) < 4 or data[0:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        seg_len = int.from_bytes(data[i + 2:i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h = int.from_bytes(data[i + 5:i + 7], "big")
            w = int.from_bytes(data[i + 7:i + 9], "big")
            return w, h
        i += 2 + seg_len
    return None


_GST: Any = None


def shrink_jpeg_gst(data: bytes, max_side: int, size: tuple[int, int], quality: int = 85) -> bytes | None:
    """Downscale with GStreamer (jpegdec/videoscale/jpegenc), which the robot ships for its camera.

    Used when Pillow is missing (the robot default). Returns None on failure. Added by the vision/look update.
    """
    global _GST
    if _GST is None:
        try:
            import gi

            gi.require_version("Gst", "1.0")
            from gi.repository import Gst

            Gst.init(None)
            _GST = Gst
        except Exception:  # noqa: BLE001
            _GST = False
    if _GST is False:
        return None
    Gst = _GST
    w, h = size
    scale = max_side / max(w, h)
    ow, oh = max(2, int(round(w * scale)) // 2 * 2), max(2, int(round(h * scale)) // 2 * 2)
    pipe = None
    try:
        pipe = Gst.parse_launch(
            "appsrc name=src caps=image/jpeg ! jpegdec ! videoconvert ! videoscale ! "
            f"video/x-raw,width={ow},height={oh} ! jpegenc quality={quality} ! appsink name=sink sync=false")
        src, sink = pipe.get_by_name("src"), pipe.get_by_name("sink")
        bus = pipe.get_bus()
        pipe.set_state(Gst.State.PLAYING)
        src.emit("push-buffer", Gst.Buffer.new_wrapped(bytes(data)))
        src.emit("end-of-stream")
        sample = None
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            sample = sink.emit("try-pull-sample", 50 * Gst.MSECOND)
            if sample is not None:
                break
            if bus.timed_pop_filtered(0, Gst.MessageType.ERROR) is not None:
                return None
        if sample is None:
            return None
        buf = sample.get_buffer()
        out = bytes(buf.extract_dup(0, buf.get_size()))
        return out if out[:2] == b"\xff\xd8" else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("gstreamer downscale failed: %s", exc)
        return None
    finally:
        if pipe is not None:
            try:
                pipe.set_state(Gst.State.NULL)
            except Exception:  # noqa: BLE001
                pass


# v3: send the camera's native 1280x720 frame untouched (no re-encode). Image tokens are a flat
# 1100 per still at default resolution whatever the pixel size (probe 2026-12-15), so full detail
# costs nothing extra. Larger frames are shrunk to this side at quality >= 85.
IMAGE_MAX_SIDE = 1280
IMAGE_QUALITY = 90


def shrink_jpeg(data: bytes, max_side: int, quality: int = 85) -> tuple[bytes, str]:
    """Downscale a JPEG so its longer side is at most max_side.

    Pillow if installed, else GStreamer (on the robot), else unchanged. Returns (bytes, note).
    Changed by the vision/look update: GStreamer fallback.
    """
    size = jpeg_size(data)
    if max_side <= 0 or size is None or max(size) <= max_side:
        return data, "unchanged"
    try:
        from PIL import Image  # optional; not installed on the robot by default
    except ImportError:
        out = shrink_jpeg_gst(data, max_side, size, quality)
        if out is None:
            return data, "unchanged (no Pillow, GStreamer resize unavailable)"
        new = jpeg_size(out) or (0, 0)
        return out, "shrunk with GStreamer %dx%d -> %dx%d" % (size[0], size[1], new[0], new[1])
    import io

    try:
        im = Image.open(io.BytesIO(data))
        im.draft("RGB", (max_side, max_side))
        im = im.convert("RGB")
        im.thumbnail((max_side, max_side))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=quality)
        return buf.getvalue(), "shrunk %dx%d -> %dx%d" % (size[0], size[1], im.size[0], im.size[1])
    except Exception as exc:  # noqa: BLE001
        return data, "unchanged (resize failed: %s)" % exc


# ------------------------------------------------------------------ audio helpers
class Resampler:
    """Streaming linear resampler for PCM16 mono. Good enough for speech at these rates."""

    def __init__(self, src_rate: int, dst_rate: int) -> None:
        self.src = src_rate
        self.dst = dst_rate
        self._tail = np.zeros(0, dtype=np.float32)
        self._pos = 0.0  # next output position, in source samples, relative to _tail start

    def process(self, pcm: bytes) -> bytes:
        if self.src == self.dst or not pcm:
            return pcm
        x = np.concatenate([self._tail, np.frombuffer(pcm, dtype=np.int16).astype(np.float32)])
        step = self.src / self.dst
        if len(x) < 2:
            self._tail = x
            return b""
        n_out = int(np.floor((len(x) - 1 - self._pos) / step)) + 1
        if n_out <= 0:
            self._tail = x
            return b""
        idx = self._pos + step * np.arange(n_out)
        y = np.interp(idx, np.arange(len(x)), x)
        next_pos = self._pos + step * n_out
        keep_from = int(np.floor(next_pos))
        self._tail = x[keep_from:]
        self._pos = next_pos - keep_from
        return np.clip(np.round(y), -32768, 32767).astype(np.int16).tobytes()


_TYPE_MAP = {"string": "STRING", "number": "NUMBER", "integer": "INTEGER", "boolean": "BOOLEAN",
             "array": "ARRAY", "object": "OBJECT"}
_DROP_KEYS = {"additionalProperties", "$schema", "strict"}


def convert_schema(schema: Any) -> Any:
    """JSON Schema -> Gemini schema (uppercase types), as the old v0.10.0 Gemini backend did."""
    if isinstance(schema, list):
        return [convert_schema(s) for s in schema]
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for k, v in schema.items():
        if k in _DROP_KEYS:
            continue
        if k == "type" and isinstance(v, str):
            out[k] = _TYPE_MAP.get(v.lower(), v.upper())
        elif k in ("properties",) and isinstance(v, dict):
            out[k] = {pk: convert_schema(pv) for pk, pv in v.items()}
        elif k in ("items", "anyOf", "oneOf", "allOf"):
            out[k] = convert_schema(v)
        else:
            out[k] = v
    if out.get("type") == "OBJECT" and "properties" not in out:
        out["properties"] = {}
    return out


def tools_to_gemini(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    decls = []
    for t in tools or []:
        if t.get("type", "function") != "function":
            continue
        d: dict[str, Any] = {"name": t.get("name"), "description": t.get("description", "")}
        params = t.get("parameters")
        if params and params.get("properties"):
            d["parameters"] = convert_schema(params)
        decls.append(d)
    return [{"function_declarations": decls}] if decls else []


def _eid() -> str:
    return "event_" + uuid.uuid4().hex[:16]


# ------------------------------------------------------------------ one app connection
def optional_guide_dir() -> Path | None:
    return None


def write_build_mode(directory, mode: str) -> None:
    return None


def build_resume_text(directory, fresh: bool = False) -> str | None:
    return None



def read_build_state(directory: Path | None) -> dict[str, Any]:
    if directory is None:  # no optional build guide configured: nothing to resume
        return {}
    try:
        st = json.loads((directory / "state.json").read_text())
        return st if isinstance(st, dict) else {}
    except (OSError, ValueError):
        return {}


def write_build_mode(directory: Path, mode: str) -> None:
    """Set only the mode in state.json (the step stays); atomic so the Mac viewer never reads half a file."""
    import tempfile

    if directory is None:
        return
    st = read_build_state(directory)
    if not st:
        return
    st["mode"] = mode
    if mode == "waiting":
        st.setdefault("waiting_since", time.strftime("%Y-%m-%dT%H:%M:%S%z"))
    else:
        st.pop("waiting_since", None)
    st["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    st["updated_epoch"] = time.time()
    try:
        fd, tmp = tempfile.mkstemp(prefix=".state.", dir=str(directory))
        with os.fdopen(fd, "w") as f:
            json.dump(st, f)
        os.chmod(tmp, 0o644)
        os.replace(tmp, directory / "state.json")
    except OSError as exc:
        logger.warning("could not write build mode %s: %s", mode, exc)


def build_resume_text(directory: Path, fresh: bool = False, max_age_s: float = 3 * 3600.0) -> str | None:
    """A few lines that put a new Gemini session back on the current build step (about 100 tokens)."""
    st = read_build_state(directory)
    if st.get("mode") not in ("guiding", "waiting") or st.get("id") is None:
        return None
    if fresh and time.time() - float(st.get("updated_epoch") or 0) > max_age_s:
        return None
    try:
        guide = json.loads((directory / "guide.json").read_text())
        steps = guide["steps"]
        total = guide["meta"]["total"]
        step = next(s for s in steps if s["id"] == st["id"])
    except (OSError, ValueError, KeyError, StopIteration):
        return None
    label = f"Step {step['seq']} of {total}" if step.get("seq") else f"the alternative chapter {step['chapter']}"
    where = f"{label}, \"{step['title']}\" (chapter {step['chapter']} {step['chapter_title']})"
    if fresh:
        return (f"BUILD GUIDE NOTE: the owner was last on {where} of the workbench build; the host screen still shows it. "
                "If they asks about the build, carry on from there with optional_guide; otherwise ignore this note.")
    return (f"BUILD MODE, RESUMED AFTER A PAUSE: you are walking the owner through the workbench build with optional_guide. "
            f"The host screen shows {where}. You already explained it, so don't repeat it unless they asks. "
            "They just said hey Reachy. 'Next step', 'ready' or 'done' means optional_guide next; 'go back' means back; "
            "a question about this step means optional_guide current or detail first. Keep it short.")


class BridgeSession:
    def __init__(self, ws: Any, gemini_client_factory: Any) -> None:
        self.ws = ws
        self._client_factory = gemini_client_factory
        self.model = setting("GEMINI_MODEL", "gemini-4-live")
        self.voice = setting("GEMINI_VOICE", "Charon")
        self.app_in_rate = int(setting("BRIDGE_APP_INPUT_RATE", "16000"))
        self.app_out_rate = int(setting("BRIDGE_APP_OUTPUT_RATE", "16000"))
        self.instructions = ""
        self.tools: list[dict[str, Any]] = []
        self.session_cfg: dict[str, Any] = {}
        self.gemini_cm = None
        self.gemini = None
        self.usage: GeminiSessionLog | None = None
        self.up_resampler = Resampler(self.app_in_rate, GEMINI_INPUT_RATE)
        self.down_resampler = Resampler(GEMINI_OUTPUT_RATE, self.app_out_rate)
        self.response_id: str | None = None
        self.response_has_audio = False
        self.drop_output = False  # after response.cancel
        self.assistant_text = ""
        self.user_text = ""
        self.pending_tool_outputs = 0
        self.send_lock = asyncio.Lock()
        self.started = False
        self.stats = {"audio_in_bytes": 0, "audio_out_bytes": 0, "tool_calls": 0, "interruptions": 0,
                      "images_sent": 0, "image_bytes": 0}
        # Camera: the app sends function_call_output {"image_attached": true}, then a user message with
        # the JPEG as input_image, then response.create. The tool result is held until the image arrives.
        self.held_camera_result: tuple[Any, Any, dict[str, Any]] | None = None
        self.held_camera_task: asyncio.Task | None = None
        # Build mode pause / resume
        self.guide_dir = optional_guide_dir()
        self.wake_log = Path(os.path.expanduser(setting("BRIDGE_WAKE_LOG", "~/reachy_wake_app/logs/detections.jsonl")
                                                or "~/reachy_wake_app/logs/detections.jsonl"))
        self.build_silence_s = float(setting("BRIDGE_BUILD_SILENCE_S", "25") or 25)
        self.park_max_s = float(setting("BRIDGE_PARK_MAX_S", "5400") or 5400)
        self.gemini_task: asyncio.Task | None = None
        self.silence_task: asyncio.Task | None = None
        self.park_task: asyncio.Task | None = None
        self.wake_task: asyncio.Task | None = None
        self.keepalive_task: asyncio.Task | None = None
        self.parked = False
        self.resuming = False
        self.park_pending: str | None = None
        self.park_pending_at = 0.0
        self.park_audio_seen = False
        self.park_gate_open = False        # the cue can only come after this (wait result forwarded / cue text sent)
        self.park_gate_at = 0.0
        self.park_wait_call: str | None = None
        self.park_cue_text = ""
        self.park_heard = ""
        self.park_wake_offset = 0
        self.resume_failures = 0
        self.closing = False
        self.silence_cue_sent = False
        self.build_active_until = 0.0
        self.last_activity = time.monotonic()
        self.playback_end = 0.0
        self.ring: deque[bytes] = deque()
        self.ring_bytes = 0
        self.ring_max = int(self.app_in_rate * 2 * float(setting("BRIDGE_RESUME_BUFFER_S", "8") or 8))
        self.stats.update({"parks": 0, "resumes": 0})

    # ---- app send helpers
    async def emit(self, payload: dict[str, Any]) -> None:
        payload.setdefault("event_id", _eid())
        async with self.send_lock:
            try:
                await self.ws.send(json.dumps(payload))
            except websockets.ConnectionClosed:
                pass

    def session_object(self) -> dict[str, Any]:
        return {
            "id": "sess_" + uuid.uuid4().hex[:12],
            "object": "realtime.session",
            "type": "realtime",
            "instructions": self.instructions,
            "tools": self.tools,
            "audio": {"input": {"format": {"type": "audio/pcm", "rate": self.app_in_rate}},
                      "output": {"format": {"type": "audio/pcm", "rate": self.app_out_rate}, "voice": self.voice}},
        }

    # ---- Gemini connection
    def _live_config(self, extra_instructions: str = "") -> Any:
        from google.genai import types

        system = self.instructions + ("\n\n" + extra_instructions if extra_instructions else "")
        kwargs: dict[str, Any] = dict(
            response_modalities=["AUDIO"],
            system_instruction=system.strip() or None,
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=self.voice))
            ),
            tools=tools_to_gemini(self.tools) or None,
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
        )
        # v2 cost: bound the re-billed context (Gemini Live bills the whole context every turn).
        # Trigger must sit above the fixed system prompt + tool schemas, or it would compress every turn.
        if (setting("BRIDGE_CONTEXT_COMPRESSION", "1") or "1") != "0":
            def _int(name: str, default: int) -> int:
                try:
                    return int(setting(name, str(default)) or default)
                except (TypeError, ValueError):
                    return default
            kwargs["context_window_compression"] = types.ContextWindowCompressionConfig(
                trigger_tokens=_int("BRIDGE_COMPRESSION_TRIGGER", 16000),
                sliding_window=types.SlidingWindow(target_tokens=_int("BRIDGE_COMPRESSION_TARGET", 11000)),
            )
        # v3: default media resolution again. MEDIUM (v2) cut each still to 264 tokens but Gemini could
        # no longer count small parts; default/HIGH bill a flat 1100 tokens per still at any size.
        media_res = setting("BRIDGE_MEDIA_RESOLUTION", "default")
        if media_res and media_res.lower() != "default":
            kwargs["media_resolution"] = media_res
        thinking = setting("BRIDGE_GEMINI_THINKING")
        if thinking:
            kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=thinking)
        return types.LiveConnectConfig(**{k: v for k, v in kwargs.items() if v is not None})

    async def connect_gemini(self, extra_instructions: str = "") -> None:
        client = self._client_factory()
        self.usage = GeminiSessionLog(model=self.model, voice=self.voice).start()
        self.gemini_cm = client.aio.live.connect(model=self.model, config=self._live_config(extra_instructions))
        self.gemini = await self.gemini_cm.__aenter__()
        logger.info("Gemini Live connected model=%s voice=%s tools=%d", self.model, self.voice, len(self.tools))

    async def close_gemini(self, reason: str) -> None:
        if self.gemini_cm is not None:
            try:
                await self.gemini_cm.__aexit__(None, None, None)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Gemini close: %s", exc)
            self.gemini_cm = None
            self.gemini = None
        if self.usage is not None:
            self.usage.end(reason)
            self.usage = None

    # ---- main loop
    async def run(self) -> None:
        await self.emit({"type": "session.created", "session": self.session_object()})
        try:
            async for raw in self.ws:
                try:
                    ev = json.loads(raw)
                except (TypeError, json.JSONDecodeError):
                    continue
                etype = ev.get("type")
                if etype == "session.update":
                    await self.on_session_update(ev.get("session") or {})
                    if not self.started:
                        self.started = True
                        note = build_resume_text(self.guide_dir, fresh=True) or ""
                        if note:
                            logger.info("build guide note added to the new session")
                        await self.connect_gemini(note)
                        self.gemini_task = asyncio.create_task(self.gemini_loop(), name="gemini-recv")
                        self.silence_task = asyncio.create_task(self.silence_watch(), name="build-silence")
                elif not self.started:
                    logger.debug("ignoring %s before session.update", etype)
                elif etype == "input_audio_buffer.append":
                    await self._guarded(self.on_audio(ev.get("audio") or ""), etype)
                elif etype == "conversation.item.create":
                    await self._guarded(self.on_item(ev.get("item") or {}), etype)
                elif etype == "response.create":
                    pass  # Gemini starts responses on its own (server VAD / after tool results)
                elif etype == "response.cancel":
                    self.drop_output = True
                elif etype in ("input_audio_buffer.commit", "input_audio_buffer.clear",
                               "conversation.item.truncate", "output_audio_buffer.clear"):
                    pass
                else:
                    logger.debug("unhandled app event %s", etype)
        finally:
            self.closing = True
            for task in (self.gemini_task, self.silence_task, self.park_task, self.wake_task, self.keepalive_task,
                         self.held_camera_task):
                if task is not None and not task.done():
                    task.cancel()
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):  # noqa: BLE001
                        pass
            if self.parked:
                write_build_mode(self.guide_dir, "waiting")  # the viewer keeps the step; next wake resumes it
            await self.close_gemini("app_disconnected")
            logger.info("session closed stats=%s", self.stats)

    async def _guarded(self, coro: Any, what: str) -> None:
        """A send to a Gemini session that is closing (park, go_away) must not end the app connection."""
        try:
            await coro
        except websockets.ConnectionClosed:
            raise
        except Exception as exc:  # noqa: BLE001
            if self.gemini is None or self.parked or self.resuming:
                logger.debug("dropped %s during park/resume: %s", what, exc)
            else:
                logger.warning("%s failed: %s: %s", what, type(exc).__name__, exc)

    async def on_session_update(self, session: dict[str, Any]) -> None:
        new_instructions = session.get("instructions")
        new_tools = session.get("tools")
        changed_instr = isinstance(new_instructions, str) and new_instructions != self.instructions
        changed_tools = isinstance(new_tools, list) and new_tools != self.tools
        if isinstance(new_instructions, str):
            self.instructions = new_instructions
        if isinstance(new_tools, list):
            self.tools = new_tools
        self.session_cfg.update(session)
        if self.started and self.gemini is not None and (changed_instr or changed_tools):
            try:
                await self.gemini.send_context_update(
                    system_instruction=self.instructions if changed_instr else None,
                    tools=tools_to_gemini(self.tools) if changed_tools else None,
                )
                logger.info("Gemini context updated (instructions=%s tools=%s)", changed_instr, changed_tools)
            except Exception as exc:  # noqa: BLE001
                logger.warning("send_context_update failed (%s); reconnecting Gemini session", exc)
                await self.close_gemini("context_update_failed")
                await self.connect_gemini()
        await self.emit({"type": "session.updated", "session": self.session_object()})

    async def on_audio(self, b64: str) -> None:
        if self.parked or self.resuming:
            self._ring_add(base64.b64decode(b64))  # nothing goes to Gemini while parked
            return
        if self.gemini is None:
            return
        await self._send_pcm(base64.b64decode(b64))

    def _ring_add(self, pcm: bytes) -> None:
        self.ring.append(pcm)
        self.ring_bytes += len(pcm)
        while self.ring_bytes > self.ring_max and len(self.ring) > 1:
            self.ring_bytes -= len(self.ring.popleft())

    async def _send_pcm(self, pcm: bytes) -> None:
        from google.genai import types

        self.stats["audio_in_bytes"] += len(pcm)
        pcm16k = self.up_resampler.process(pcm)
        if pcm16k:
            await self.gemini.send_realtime_input(
                audio=types.Blob(data=pcm16k, mime_type=f"audio/pcm;rate={GEMINI_INPUT_RATE}")
            )

    async def on_item(self, item: dict[str, Any]) -> None:
        if self.parked or self.resuming:
            logger.info("parked: dropped app item type=%s", item.get("type"))
            return
        if self.gemini is None:
            return
        from google.genai import types

        self.last_activity = time.monotonic()
        itype = item.get("type")
        if itype == "function_call_output":
            call_id = item.get("call_id")
            output = item.get("output") or ""
            try:
                parsed = json.loads(output)
                response = parsed if isinstance(parsed, dict) else {"result": parsed}
            except (TypeError, json.JSONDecodeError):
                response = {"result": output}
            pending = getattr(self, "pending_calls", None)
            if pending is not None and call_id not in pending:
                # Not a call this Gemini session made (an app idle move, or a result that outlived a park).
                logger.info("dropped tool result for unknown call_id=%s", call_id)
                return
            name = pending.pop(call_id, None) if pending is not None else None
            if call_id is not None and call_id == self.park_wait_call:
                self.open_park_gate()
            if name == "camera" and response.get("image_attached") is True:
                # A second camera result before the first image: release the first one without its image.
                await self.flush_held_camera("another camera result before image")
            elif self.held_camera_result is not None:
                # Another tool finished while the camera image is still on its way: forward it, keep holding.
                logger.info("tool result forwarded while camera image pending call_id=%s name=%s", call_id, name)
            if name == "camera" and response.get("image_attached") is True:
                # Wait for the image item that follows, so Gemini answers the tool call with the photo in context.
                self.held_camera_result = (call_id, name, response)
                self.held_camera_task = asyncio.create_task(self._held_camera_timeout())
                logger.info("camera tool result held for image call_id=%s", call_id)
                return
            await self.gemini.send_tool_response(
                function_responses=[types.FunctionResponse(id=call_id, name=name, response=response)]
            )
            logger.info("tool result forwarded call_id=%s name=%s", call_id, name)
        elif itype == "message":
            content = [c for c in item.get("content") or [] if isinstance(c, dict)]
            images = [img for img in (decode_input_image(c) for c in content) if img is not None]
            texts = [c.get("text", "") for c in content]
            text = " ".join(t for t in texts if t).strip()
            if images:
                for mime, data in images:
                    await self.send_camera_image(mime, data)
                return
            if text:
                await self.flush_held_camera("text message before image")
                await self.gemini.send_client_content(
                    turns=types.Content(role="user", parts=[types.Part(text=text)]), turn_complete=True
                )

    async def _held_camera_timeout(self) -> None:
        try:
            await asyncio.sleep(CAMERA_IMAGE_WAIT_S)
        except asyncio.CancelledError:
            return
        self.held_camera_task = None
        await self.flush_held_camera("no image arrived")

    async def flush_held_camera(self, why: str) -> None:
        """Send a held camera tool result without an image (image missing or superseded)."""
        held = self.held_camera_result
        if held is None:
            return
        self.held_camera_result = None
        task, self.held_camera_task = self.held_camera_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        from google.genai import types

        call_id, name, response = held
        if self.gemini is not None:
            await self.gemini.send_tool_response(
                function_responses=[types.FunctionResponse(id=call_id, name=name, response=response)]
            )
        logger.warning("camera tool result forwarded without image (%s) call_id=%s", why, call_id)

    async def send_camera_image(self, mime: str, data: bytes) -> None:
        """Forward a camera JPEG to Gemini Live as an inline image in a user turn (client content).

        send_realtime_input(video=...) was tried with gemini-4-live / google-genai 3.9.0 / v1beta and the
        model said it saw no image; send_client_content with inline_data worked.
        """
        from google.genai import types

        held = self.held_camera_result
        self.held_camera_result = None
        task, self.held_camera_task = self.held_camera_task, None
        if task is not None:
            task.cancel()
        if held is not None:
            call_id, name, response = held
            await self.gemini.send_tool_response(
                function_responses=[types.FunctionResponse(id=call_id, name=name, response=response)]
            )
            logger.info("camera tool result forwarded call_id=%s", call_id)
        original_bytes = len(data)
        data, note = await asyncio.to_thread(
            shrink_jpeg, data, int(setting("BRIDGE_IMAGE_MAX_SIDE", str(IMAGE_MAX_SIDE)) or IMAGE_MAX_SIDE),
            max(85, int(setting("BRIDGE_IMAGE_QUALITY", str(IMAGE_QUALITY)) or IMAGE_QUALITY)))  # off the relay loop
        await self.gemini.send_client_content(
            turns=types.Content(role="user", parts=[types.Part(inline_data=types.Blob(data=data, mime_type=mime))]),
            turn_complete=True,
        )
        self.stats["images_sent"] += 1
        self.stats["image_bytes"] += len(data)
        if self.usage is not None:
            self.usage.add_image(len(data))
        logger.info("camera image forwarded to Gemini mime=%s bytes=%d (from %d, %s) size=%s with_tool_result=%s",
                    mime, len(data), original_bytes, note, jpeg_size(data), held is not None)

    # ---- build mode: park the Gemini session between steps, resume on "hey Reachy"
    def note_audio_out(self, nbytes: int) -> None:
        """Track when the app will finish playing what was sent (it plays in real time)."""
        now = time.monotonic()
        self.playback_end = max(self.playback_end, now) + nbytes / (2.0 * self.app_out_rate)
        self.last_activity = now

    def on_user_speech(self, text: str = "") -> None:
        now = time.monotonic()
        self.last_activity = now
        self.silence_cue_sent = False
        # the owner saying more than a quick "ok, thanks" after the cue has played means they aren't done: stay
        # connected. Transcripts lag the audio, so count from the end of the cue's playback.
        if self.park_pending is not None and self.park_gate_open and now > max(self.park_gate_at, self.playback_end) + 1.0:
            self.park_heard += text  # transcript chunks carry their own spaces
            words = re.findall(r"[a-z']+", self.park_heard.lower())
            if sum(1 for w in words if w not in ACK_WORDS) >= 2:  # "ok, thanks" is not "wait, which screw?"
                logger.info("the owner kept talking after the wait cue; not pausing")
                self.cancel_park(revert=True)


    def cancel_park(self, revert: bool = False) -> None:
        """revert: a wait park that won't happen puts the Mac viewer back from "waiting" to "guiding"."""
        if revert and self.park_pending == "wait":
            write_build_mode(self.guide_dir, "guiding")
        self.park_pending = None
        self.park_wait_call = None
        self.park_gate_open = False

    def request_park(self, why: str, wait_call: str | None = None) -> None:
        """Arm a park. The cue only counts once the gate opens: after the wait result reaches Gemini
        (wait_call) or right away for the silence cue, which the bridge sends itself."""
        self.park_pending = why
        self.park_pending_at = time.monotonic()
        self.park_audio_seen = False
        self.park_cue_text = ""
        self.park_wait_call = wait_call
        self.park_gate_open = False
        self.park_wake_offset = self._wake_size()  # a "hey Reachy" during the cue still counts
        if wait_call is None:
            self.open_park_gate()
        if self.park_task is None or self.park_task.done():
            self.park_task = asyncio.create_task(self._park_when_quiet(), name="build-park")

    def open_park_gate(self) -> None:
        if self.park_pending is None:
            return
        self.park_gate_open = True
        self.park_gate_at = time.monotonic()
        self.park_cue_text = ""
        self.park_heard = ""

    def _speaking(self, now: float) -> bool:
        return self.response_id is not None or now < self.playback_end + 0.8

    def _wake_size(self) -> int:
        try:
            return self.wake_log.stat().st_size
        except OSError:
            return 0

    def wake_listener_ok(self) -> bool:
        """The local wake word app must be listening, or a park could never be resumed by voice."""
        try:
            st = self.wake_log.stat()
            with open(self.wake_log, "rb"):
                pass
        except OSError as exc:
            logger.warning("build mode: wake log unavailable (%s); staying connected", exc)
            return False
        if time.time() - st.st_mtime > WAKE_LOG_FRESH_S:
            logger.warning("build mode: wake log is %.0f s old; wake app not listening, staying connected",
                           time.time() - st.st_mtime)
            return False
        return True

    async def _park_when_quiet(self) -> None:
        """Park once the cue has been spoken and played out, with no tool still running.

        Fallback: PARK_MAX_WAIT_S after the gate opened without a recognizable cue, park anyway when quiet.
        """
        while True:
            await asyncio.sleep(0.25)
            if self.park_pending is None or self.parked or self.gemini is None:
                return
            now = time.monotonic()
            if not self.park_gate_open:
                if now - self.park_pending_at > PARK_MAX_WAIT_S + 15:  # the wait result never came back
                    logger.info("build mode: wait result never forwarded; not pausing")
                    self.cancel_park(revert=True)
                    return
                continue
            tool_busy = bool(getattr(self, "pending_calls", None)) or self.held_camera_result is not None
            speaking = self._speaking(now)
            waited = now - self.park_gate_at
            if tool_busy:  # never park under a running tool: its result and state write would be lost
                continue
            if self.park_audio_seen and not speaking:
                break
            if waited > PARK_MAX_WAIT_S and (not speaking or waited > PARK_MAX_WAIT_S + 15):
                break
        if not self.wake_listener_ok():
            self.cancel_park(revert=True)
            return
        await self.park(self.park_pending or "wait")

    async def park(self, why: str) -> None:
        if self.parked or self.closing:
            return
        offset = self.park_wake_offset if self.park_pending is not None else self._wake_size()
        self.cancel_park()
        self.parked = True
        self.drop_output = False
        self.ring.clear()
        self.ring_bytes = 0
        self.stats["parks"] += 1
        task, self.gemini_task = self.gemini_task, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self.held_camera_result = None
        if self.held_camera_task is not None:
            self.held_camera_task.cancel()
            self.held_camera_task = None
        await self.flush_user_transcript()
        await self.finish_response("completed")
        await self.close_gemini(f"build_park_{why}")
        write_build_mode(self.guide_dir, "waiting")
        self.wake_task = asyncio.create_task(self._wait_for_wake(offset), name="build-wake")
        self.keepalive_task = asyncio.create_task(self._keepalive(), name="build-keepalive")
        logger.info("build mode: Gemini session closed (%s); local wake word listening", why)

    async def _keepalive(self) -> None:
        """While parked, tell the app the user is around so its idle moves and inactivity sleep stay off.

        input_audio_buffer.speech_stopped only marks activity in the app (huggingface_realtime.py 1303-1306).
        Stops after BRIDGE_PARK_MAX_S, or if the wake app stops listening, so the normal idle / sleep returns.
        
        Cosmetic side effect, accepted: the app shows its "thinking" orb after each keepalive.
        """
        started = time.monotonic()
        while self.parked and time.monotonic() - started < self.park_max_s:
            try:
                if time.time() - self.wake_log.stat().st_mtime > WAKE_LOG_FRESH_S * 2:
                    logger.warning("build mode: wake app went quiet while parked; letting normal idle/sleep resume")
                    return
            except OSError:
                return
            await self.emit({"type": "input_audio_buffer.speech_stopped", "audio_end_ms": 0,
                             "item_id": "item_" + uuid.uuid4().hex[:12]})
            await asyncio.sleep(PARK_KEEPALIVE_S)

    def _new_wake(self, offset: int) -> tuple[bool, int]:
        """Read detections.jsonl past offset; return (a wake was detected, new offset). Never raises."""
        try:
            size = self.wake_log.stat().st_size
            if size < offset:  # rotated or truncated
                offset = 0
            if size == offset:
                return False, offset
            with open(self.wake_log, "rb") as f:
                f.seek(offset)
                data = f.read(size - offset)
        except OSError as exc:
            logger.debug("wake log read failed: %s", exc)
            return False, offset
        lines = data.split(b"\n")
        tail = lines.pop()  # partial line (if any) is read again next time
        offset += len(data) - len(tail)
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict) and rec.get("event") == "detection" and rec.get("detection") == "wake":
                return True, offset
        return False, offset

    async def _wait_for_wake(self, offset: int) -> None:
        while self.parked and not self.closing:
            await asyncio.sleep(0.2)
            try:
                woke, offset = self._new_wake(offset)
                if woke and self.parked:
                    await self.resume("wake")
                    return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("wake watch error (still listening): %s", exc)

    async def resume(self, trigger: str) -> None:
        if not self.parked or self.closing:
            return
        self.parked = False
        self.resuming = True  # audio keeps filling the ring buffer until the new session is up
        if self.keepalive_task is not None:
            self.keepalive_task.cancel()
            self.keepalive_task = None
        note = build_resume_text(self.guide_dir) or ""
        try:
            await asyncio.wait_for(self.connect_gemini(note), RESUME_CONNECT_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 (includes TimeoutError on a bad network)
            self.resume_failures += 1
            logger.error("build mode resume failed (%s, %d in a row); still parked", exc, self.resume_failures)
            await self.close_gemini("resume_failed")
            self.resuming = False
            self.parked = True
            self.wake_task = asyncio.create_task(self._wait_for_wake(self._wake_size()), name="build-wake")
            if self.resume_failures < MAX_RESUME_FAILURES:
                self.keepalive_task = asyncio.create_task(self._keepalive(), name="build-keepalive")
            else:
                logger.error("build mode: resume keeps failing; letting normal idle/sleep resume")
            return
        if self.closing:  # the app left while we were connecting
            await self.close_gemini("app_disconnected")
            self.resuming = False
            return
        self.resume_failures = 0
        self.drop_output = False
        self.gemini_task = asyncio.create_task(self.gemini_loop(), name="gemini-recv")
        sent = 0
        while self.ring:  # "hey Reachy, next step" was said before the session existed
            chunk = self.ring.popleft()
            self.ring_bytes -= len(chunk)
            sent += len(chunk)
            await self._send_pcm(chunk)
        self.resuming = False
        now = time.monotonic()
        self.build_active_until = now + BUILD_ACTIVE_S
        self.last_activity = now
        self.silence_cue_sent = False
        self.stats["resumes"] += 1
        write_build_mode(self.guide_dir, "guiding")
        logger.info("build mode resumed on %s; replayed %.1f s of buffered audio", trigger,
                    sent / (2.0 * self.app_in_rate))

    async def silence_watch(self) -> None:
        """In build mode, after build_silence_s of quiet, speak the wait cue and park."""
        while True:
            await asyncio.sleep(1.0)
            now = time.monotonic()
            if (self.parked or self.resuming or self.gemini is None or self.park_pending is not None
                    or self.silence_cue_sent or now > self.build_active_until or self._speaking(now)
                    or self.held_camera_result is not None or getattr(self, "pending_calls", None)):
                continue
            if now - max(self.last_activity, self.playback_end) < self.build_silence_s:
                continue
            if not self.wake_listener_ok():
                self.silence_cue_sent = True  # don't promise a pause that can't be resumed
                continue
            from google.genai import types

            self.silence_cue_sent = True
            logger.info("build mode: %.0f s of quiet; speaking the wait cue", self.build_silence_s)
            try:
                await self.gemini.send_client_content(
                    turns=types.Content(role="user", parts=[types.Part(
                        text=f"(the owner has gone quiet. Say only this, then stop: {BUILD_WAIT_CUE})")]),
                    turn_complete=True)
            except Exception as exc:  # noqa: BLE001
                logger.warning("wait cue failed: %s", exc)
                continue
            self.request_park("silence")

    pending_calls: dict[str, str]

    # ---- Gemini -> app
    async def start_response(self) -> str:
        if self.response_id is None:
            self.response_id = "resp_" + uuid.uuid4().hex[:16]
            self.response_has_audio = False
            self.assistant_text = ""
            await self.emit({"type": "response.created",
                             "response": {"id": self.response_id, "object": "realtime.response", "status": "in_progress"}})
        return self.response_id

    async def finish_response(self, status: str = "completed") -> None:
        if self.response_id is None:
            return
        rid = self.response_id
        if self.assistant_text:
            await self.emit({"type": "response.output_audio_transcript.done", "response_id": rid,
                             "item_id": "item_" + rid, "output_index": 0, "content_index": 0,
                             "transcript": self.assistant_text.strip()})
        if self.response_has_audio:
            await self.emit({"type": "response.output_audio.done", "response_id": rid,
                             "item_id": "item_" + rid, "output_index": 0, "content_index": 0})
        await self.emit({"type": "response.done",
                         "response": {"id": rid, "object": "realtime.response", "status": status}})
        self.response_id = None

    async def flush_user_transcript(self) -> None:
        text = self.user_text.strip()
        self.user_text = ""
        if text:
            await self.emit({"type": "conversation.item.input_audio_transcription.completed",
                             "item_id": "item_" + uuid.uuid4().hex[:12], "content_index": 0, "transcript": text})

    async def gemini_loop(self) -> None:
        self.pending_calls = {}
        while self.gemini is not None:
            try:
                async for msg in self.gemini.receive():
                    await self.on_gemini_message(msg)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("Gemini receive ended: %s: %s", type(exc).__name__, exc)
                await self.emit({"type": "error", "error": {"type": "gemini_error", "message": str(exc)[:300]}})
                return

    async def on_gemini_message(self, msg: Any) -> None:
        if self.usage is not None and getattr(msg, "usage_metadata", None) is not None:
            self.usage.add_usage(msg.usage_metadata)

        sc = getattr(msg, "server_content", None)
        if sc is not None:
            if getattr(sc, "interrupted", None):
                self.stats["interruptions"] += 1
                # The app stops playback on input_audio_buffer.speech_started (huggingface_realtime.py 1294-1300).
                await self.emit({"type": "input_audio_buffer.speech_started", "audio_start_ms": 0,
                                 "item_id": "item_" + uuid.uuid4().hex[:12]})
                await self.finish_response("cancelled")
                self.drop_output = False
                self.playback_end = time.monotonic()  # playback stopped: the owner's words now count right away
                if self.park_pending is not None and self.park_gate_open:
                    # the owner cut into the cue: don't park on the cut-off cue. Wait for a fresh cue, or the fallback
                    # timer from now, so his (late-arriving) transcript can still cancel the park.
                    self.park_audio_seen = False
                    self.park_gate_at = time.monotonic() - 1.0

            it = getattr(sc, "input_transcription", None)
            if it is not None and getattr(it, "text", None):
                self.on_user_speech(it.text)
                self.user_text += it.text
                await self.emit({"type": "conversation.item.input_audio_transcription.delta",
                                 "item_id": "item_user", "content_index": 0, "delta": it.text})

            ot = getattr(sc, "output_transcription", None)
            if ot is not None and getattr(ot, "text", None) and not self.drop_output:
                await self.flush_user_transcript()
                rid = await self.start_response()
                self.assistant_text += ot.text
                if self.park_pending is not None and self.park_gate_open:
                    self.park_cue_text += ot.text.lower()
                    if any(w in self.park_cue_text for w in CUE_WORDS):
                        self.park_audio_seen = True
                await self.emit({"type": "response.output_audio_transcript.delta", "response_id": rid,
                                 "item_id": "item_" + rid, "output_index": 0, "content_index": 0, "delta": ot.text})

            mt = getattr(sc, "model_turn", None)
            if mt is not None and mt.parts:
                for part in mt.parts:
                    blob = getattr(part, "inline_data", None)
                    if blob is None or not blob.data or self.drop_output:
                        continue
                    await self.flush_user_transcript()
                    rid = await self.start_response()
                    data = blob.data if isinstance(blob.data, bytes) else base64.b64decode(blob.data)
                    out = self.down_resampler.process(data)
                    if out:
                        self.response_has_audio = True
                        self.stats["audio_out_bytes"] += len(out)
                        self.note_audio_out(len(out))
                        await self.emit({"type": "response.output_audio.delta", "response_id": rid,
                                         "item_id": "item_" + rid, "output_index": 0, "content_index": 0,
                                         "delta": base64.b64encode(out).decode("ascii")})

            if getattr(sc, "turn_complete", None):
                await self.flush_user_transcript()
                await self.finish_response("completed")
                self.drop_output = False

        tc = getattr(msg, "tool_call", None)
        if tc is not None and tc.function_calls:
            await self.flush_user_transcript()
            rid = await self.start_response()
            for fc in tc.function_calls:
                call_id = fc.id or ("call_" + uuid.uuid4().hex[:12])
                self.pending_calls[call_id] = fc.name
                self.stats["tool_calls"] += 1
                self.last_activity = time.monotonic()
                await self.emit({"type": "response.function_call_arguments.done", "response_id": rid,
                                 "item_id": "item_" + call_id, "output_index": 0, "call_id": call_id,
                                 "name": fc.name, "arguments": json.dumps(dict(fc.args or {}))})
                logger.info("tool call from Gemini: %s call_id=%s", fc.name, call_id)

        cancel = getattr(msg, "tool_call_cancellation", None)
        if cancel is not None:
            logger.info("Gemini cancelled tool calls: %s", getattr(cancel, "ids", None))

        if getattr(msg, "go_away", None) is not None:
            logger.warning("Gemini go_away received; closing app connection so the app reconnects")
            await self.ws.close()


def make_client_factory() -> Any:
    from google import genai
    from google.genai import types

    key = setting("GEMINI_API_KEY")
    if not key:
        raise SystemExit("GEMINI_API_KEY is not set (environment or ~/.config/reachy_brains/env)")
    return lambda: genai.Client(api_key=key, http_options=types.HttpOptions(api_version="v1beta"))


async def serve(host: str, port: int) -> None:
    factory = make_client_factory()

    async def handler(ws: Any) -> None:
        path = getattr(getattr(ws, "request", None), "path", "")
        logger.info("app connected path=%s", path)
        await BridgeSession(ws, factory).run()

    async with websockets.serve(handler, host, port, max_size=16 * 2**20):
        logger.info("gemini_bridge listening on ws://%s:%d/v1/realtime", host, port)
        await asyncio.Future()


def main() -> None:
    logging.basicConfig(level=os.environ.get("BRIDGE_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    host = setting("BRIDGE_HOST", "127.0.0.1")
    port = int(setting("BRIDGE_PORT", "8765"))
    asyncio.run(serve(host, port))


if __name__ == "__main__":
    main()

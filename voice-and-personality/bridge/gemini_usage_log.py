"""gemini_usage_log: one JSON line per Gemini Live session on the robot.

Writes to ~/reachy_brains/usage.jsonl (override with REACHY_BRAINS_USAGE_LOG). Standard library only.
Designed to be called from whatever code holds the Gemini Live session (a future Gemini backend or
proxy). reachy_mini_conversation_app 1.3.1 has no Gemini backend, so nothing calls this yet; see
README "Gemini usage log".

Line format (one per session):
  {"type": "gemini_live_session", "session_id": "...", "model": "gemini-4-live", "voice": "Charon",
   "start": "2026-12-15T13:05:00+00:00", "end": "...", "seconds_connected": 123.4,
   "usage": {"prompt_tokens": N, "response_tokens": N, "thoughts_tokens": N, "total_tokens": N,
             "prompt_by_modality": {"TEXT": N, "AUDIO": N}, "response_by_modality": {"AUDIO": N}},
   "usage_reports": K, "end_reason": "closed"}

Usage:
  from gemini_usage_log import GeminiSessionLog
  with GeminiSessionLog(model="gemini-4-live", voice="Charon") as log:
      async for msg in session.receive():
          log.add_usage(getattr(msg, "usage_metadata", None))   # SDK object or dict, may be None
  # or log.start() / log.add_usage(...) / log.end("reason")

Each usage_metadata report from the Live API covers the latest turn, so reports are summed.
"""

from __future__ import annotations

import atexit
import json
import os
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_USAGE_LOG = "~/reachy_brains/usage.jsonl"
_WRITE_LOCK = threading.Lock()


def usage_log_path() -> Path:
    return Path(os.environ.get("REACHY_BRAINS_USAGE_LOG") or DEFAULT_USAGE_LOG).expanduser()


def _get(obj: Any, *names: str) -> Any:
    for name in names:
        if obj is None:
            return None
        if isinstance(obj, dict):
            if name in obj:
                return obj[name]
        elif hasattr(obj, name):
            return getattr(obj, name)
    return None


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


class GeminiSessionLog:
    """Accumulates one Gemini Live session and appends one JSON line when it ends."""

    def __init__(self, model: str = "gemini-4-live", voice: str | None = None, path: Path | None = None) -> None:
        self.model = model
        self.voice = voice
        self.path = Path(path) if path else usage_log_path()
        self.session_id = uuid.uuid4().hex[:12]
        self._start_wall: float | None = None
        self._start_mono: float | None = None
        self._ended = False
        self._reports = 0
        self._totals = {"prompt_tokens": 0, "response_tokens": 0, "thoughts_tokens": 0, "total_tokens": 0}
        self._prompt_mod: dict[str, int] = {}
        self._response_mod: dict[str, int] = {}
        self._images = 0
        self._image_bytes = 0
        self._lock = threading.Lock()

    # -- lifecycle
    def start(self) -> "GeminiSessionLog":
        self._start_wall = time.time()
        self._start_mono = time.monotonic()
        atexit.register(self.end, "process_exit")
        return self

    def add_usage(self, usage: Any) -> None:
        """Add one usage_metadata report (google-genai UsageMetadata, or its dict form)."""
        if usage is None:
            return
        with self._lock:
            self._reports += 1
            for key, names in (
                ("prompt_tokens", ("prompt_token_count", "promptTokenCount")),
                ("response_tokens", ("response_token_count", "responseTokenCount")),
                ("thoughts_tokens", ("thoughts_token_count", "thoughtsTokenCount")),
                ("total_tokens", ("total_token_count", "totalTokenCount")),
            ):
                val = _get(usage, *names)
                if isinstance(val, (int, float)):
                    self._totals[key] += int(val)
            for detail_names, bucket in (
                (("prompt_tokens_details", "promptTokensDetails"), self._prompt_mod),
                (("response_tokens_details", "responseTokensDetails"), self._response_mod),
            ):
                for d in _get(usage, *detail_names) or []:
                    modality = _get(d, "modality")
                    modality = getattr(modality, "value", modality)
                    count = _get(d, "token_count", "tokenCount")
                    if modality and isinstance(count, (int, float)):
                        bucket[str(modality)] = bucket.get(str(modality), 0) + int(count)

    def add_image(self, nbytes: int) -> None:
        """Count one camera image forwarded to Gemini (decoded JPEG bytes)."""
        with self._lock:
            self._images += 1
            self._image_bytes += int(nbytes)

    def end(self, reason: str = "closed") -> dict[str, Any] | None:
        with self._lock:
            if self._ended or self._start_wall is None or self._start_mono is None:
                return None
            self._ended = True
            end_wall = time.time()
            record: dict[str, Any] = {
                "type": "gemini_live_session",
                "session_id": self.session_id,
                "model": self.model,
                "voice": self.voice,
                "start": _iso(self._start_wall),
                "end": _iso(end_wall),
                "seconds_connected": round(time.monotonic() - self._start_mono, 1),
                "usage": None,
                "usage_reports": self._reports,
                "end_reason": reason,
            }
            if self._images:
                record["images_sent"] = self._images
                record["image_bytes"] = self._image_bytes
            if self._reports:
                record["usage"] = dict(self._totals)
                record["usage"]["prompt_by_modality"] = dict(self._prompt_mod)
                record["usage"]["response_by_modality"] = dict(self._response_mod)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(record) + "\n"
            with _WRITE_LOCK, self.path.open("a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            return record  # never let logging break the conversation
        return record

    def __enter__(self) -> "GeminiSessionLog":
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.end("error" if exc_type else "closed")

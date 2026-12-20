"""Shared countdown timer manager and sleep-lock for Reachy Mini.

Prefixed with '_' so reachy_mini_conversation_app's external tool loader does not
try to register this module as a tool itself.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import os
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

TIMER_LOCK_PATH = "/tmp/reachy_active_timers.json"
def _resolve_eink_url() -> str:
    raw = (os.environ.get("REACHY_EINK_URL") or os.environ.get("REACHY_EINK_SERVICE") or "http://127.0.0.1:8770/screen").strip().rstrip("/")
    return raw if raw.endswith("/screen") else f"{raw}/screen"


EINK_URL = _resolve_eink_url()


def _pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def format_duration(seconds: float) -> str:
    secs = max(0, int(round(seconds)))
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    parts: list[str] = []
    if h:
        parts.append(f"{h} hour" + ("s" if h != 1 else ""))
    if m:
        parts.append(f"{m} minute" + ("s" if m != 1 else ""))
    if s or not parts:
        parts.append(f"{s} second" + ("s" if s != 1 else ""))
    return " ".join(parts)


def read_lock_file_active_timers(path: str = TIMER_LOCK_PATH) -> list[dict[str, Any]]:
    """Cross-process check: return active timers from the lock file if owning PID is alive."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, TypeError):
        return []
    if not isinstance(data, dict):
        return []
    pid = data.get("pid")
    if not _pid_alive(pid):
        return []
    now = time.time()
    active = []
    for t in data.get("timers", []):
        if isinstance(t, dict) and float(t.get("ends_at", 0)) > now:
            active.append(t)
    return active


@dataclass
class _TimerEntry:
    timer_id: str
    label: str
    duration_s: float
    started_at: float
    ends_at: float
    show_on_screen: bool = False
    task: asyncio.Task[None] | None = field(default=None, repr=False)


class TimerManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._timers: dict[str, _TimerEntry] = {}
        self._seq = 0
        self._sync_lock_file()

    def _sync_lock_file(self) -> None:
        now = time.time()
        with self._lock:
            payload = {
                "pid": os.getpid(),
                "updated_at": now,
                "timers": [
                    {
                        "id": e.timer_id,
                        "label": e.label,
                        "duration_s": e.duration_s,
                        "ends_at": e.ends_at,
                    }
                    for e in sorted(self._timers.values(), key=lambda x: x.ends_at)
                    if e.ends_at > now
                ],
            }
        try:
            if not payload["timers"]:
                # Only remove a lock file this process owns; another live process's timers must keep their lock.
                try:
                    with open(TIMER_LOCK_PATH, "r", encoding="utf-8") as fh:
                        owner = json.load(fh).get("pid")
                except FileNotFoundError:
                    return
                except (OSError, ValueError, AttributeError):
                    owner = os.getpid()
                if owner in (os.getpid(), None) or not _pid_alive(owner):
                    os.remove(TIMER_LOCK_PATH)
                return
            tmp = f"{TIMER_LOCK_PATH}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            os.replace(tmp, TIMER_LOCK_PATH)
        except OSError as exc:
            logger.warning("Failed to update timer lock file %s: %s", TIMER_LOCK_PATH, exc)

    def has_active_timers(self) -> bool:
        now = time.time()
        with self._lock:
            if any(e.ends_at > now for e in self._timers.values()):
                return True
        return bool(read_lock_file_active_timers())

    def list_timers(self) -> list[dict[str, Any]]:
        now = time.time()
        out: list[dict[str, Any]] = []
        with self._lock:
            for e in sorted(self._timers.values(), key=lambda x: x.ends_at):
                rem = max(0.0, e.ends_at - now)
                if rem <= 0:
                    continue
                ends_dt = datetime.datetime.fromtimestamp(e.ends_at)
                out.append(
                    {
                        "timer_id": e.timer_id,
                        "label": e.label,
                        "duration_seconds": round(e.duration_s, 1),
                        "remaining_seconds": round(rem, 1),
                        "remaining_text": format_duration(rem),
                        "ends_at": ends_dt.strftime("%-I:%M:%S %p"),
                        "show_on_screen": e.show_on_screen,
                    }
                )
        return out

    def _refresh_activity(self, deps: Any, reason: str) -> None:
        handler = getattr(deps, "handler", None)
        if handler is None:
            return
        try:
            mark = getattr(handler, "_mark_activity", None)
            if callable(mark):
                mark(reason)
            elif hasattr(handler, "last_activity_time"):
                handler.last_activity_time = time.monotonic()
        except Exception as exc:
            logger.debug("Could not refresh handler activity: %s", exc)

    async def _post_eink(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        def _send() -> dict[str, Any]:
            data = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                EINK_URL,
                data=data,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}

        try:
            res = await asyncio.to_thread(_send)
            if isinstance(res, dict) and (not res.get("ok") or not res.get("sent")):
                logger.warning("E-ink timer sync not confirmed: %s", res)
            return res
        except Exception as exc:
            logger.warning("Best-effort e-ink timer sync failed: %s", exc)
            return None

    async def set_timer(
        self,
        duration_seconds: float,
        label: str = "timer",
        deps: Any = None,
        show_on_screen: bool = False,
    ) -> dict[str, Any]:
        clean_label = (label or "timer").strip() or "timer"
        now = time.time()
        ends_at = now + float(duration_seconds)
        with self._lock:
            self._seq += 1
            tid = f"t{self._seq}"
            entry = _TimerEntry(
                timer_id=tid,
                label=clean_label,
                duration_s=float(duration_seconds),
                started_at=now,
                ends_at=ends_at,
                show_on_screen=bool(show_on_screen),
            )
            self._timers[tid] = entry
        self._sync_lock_file()

        loop = asyncio.get_running_loop()
        entry.task = loop.create_task(self._run_timer(entry, deps), name=f"reachy-timer-{tid}")

        if show_on_screen:
            loop.create_task(
                self._post_eink(
                    {
                        "action": "timer",
                        "timer_id": tid,
                        "ends_at": ends_at,
                        "minutes": round(float(duration_seconds) / 60.0, 4),
                        "label": "Timer" if clean_label.lower() == "timer" else clean_label,
                    }
                ),
                name=f"reachy-timer-eink-{tid}",
            )

        logger.info(
            "Timer set: id=%s label=%r duration_s=%.1f show_on_screen=%s (sleep lock active)",
            tid,
            clean_label,
            duration_seconds,
            show_on_screen,
        )
        ends_dt = datetime.datetime.fromtimestamp(ends_at)
        return {
            "status": "set",
            "timer_id": tid,
            "label": clean_label,
            "duration_seconds": round(float(duration_seconds), 1),
            "duration_text": format_duration(duration_seconds),
            "ends_at": ends_dt.strftime("%-I:%M:%S %p"),
            "sleep_locked": True,
            "show_on_screen": bool(show_on_screen),
            "active_timers": self.list_timers(),
        }

    async def _run_timer(self, entry: _TimerEntry, deps: Any) -> None:
        try:
            while True:
                remaining = entry.ends_at - time.time()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(remaining, 5.0))
        except asyncio.CancelledError:
            logger.info("Timer cancelled: id=%s label=%r", entry.timer_id, entry.label)
            return

        with self._lock:
            self._timers.pop(entry.timer_id, None)
        self._sync_lock_file()
        self._refresh_activity(deps, "timer_expired")

        dur_text = format_duration(entry.duration_s)
        name_part = (
            f"{dur_text} timer"
            if entry.label.lower() in ("timer", "")
            else f"{entry.label} timer ({dur_text})"
        )
        logger.info("Timer EXPIRED: id=%s %s — announcing out loud", entry.timer_id, name_part)

        if entry.show_on_screen:
            asyncio.get_running_loop().create_task(
                self._post_eink({"action": "show_timers"}),
                name=f"reachy-timer-eink-done-{entry.timer_id}",
            )

        await self._announce_expiry(deps, name_part, entry.label, dur_text)

    async def _announce_expiry(self, deps: Any, name_part: str, label: str, dur_text: str) -> None:
        handler = getattr(deps, "handler", None)
        if handler is None:
            logger.warning("Timer expired (%s) but no live handler attached to deps", name_part)
            return

        deadline = time.monotonic() + 15.0
        while getattr(handler, "connection", None) is None and time.monotonic() < deadline:
            await asyncio.sleep(0.5)

        if getattr(handler, "connection", None) is None:
            logger.warning("Timer expired (%s) but realtime connection is closed", name_part)
            return

        event_text = (
            f"[System event — Timer finished: The {name_part} just went off! "
            f"Immediately let the owner know out loud in one short, friendly sentence that his {name_part} is up.]"
        )
        instructions = (
            f"Tell the owner out loud right now in one short, upbeat sentence that his {name_part} is up. "
            "Do not call any timer tools."
        )
        try:
            self._refresh_activity(deps, "timer_announce")
            await handler._inject_system_event(event_text, response={"instructions": instructions})
            logger.info("Timer expiry event injected into live voice session: %s", name_part)
        except Exception as exc:
            logger.error("Failed to inject timer expiry speech (%s): %s", name_part, exc)

    def cancel_timers(
        self,
        timer_id: str | None = None,
        label: str | None = None,
        deps: Any = None,
    ) -> dict[str, Any]:
        cancelled: list[dict[str, Any]] = []
        with self._lock:
            targets: list[_TimerEntry] = []
            for e in list(self._timers.values()):
                if timer_id and e.timer_id.lower() != timer_id.strip().lower():
                    continue
                if label and label.strip().lower() not in e.label.lower():
                    continue
                targets.append(e)
            any_screen = False
            for e in targets:
                self._timers.pop(e.timer_id, None)
                if e.show_on_screen:
                    any_screen = True
                if e.task is not None and not e.task.done():
                    e.task.cancel()
                cancelled.append({"timer_id": e.timer_id, "label": e.label})
            remaining_screen = [
                {"timer_id": e.timer_id, "label": e.label, "ends_at": e.ends_at}
                for e in self._timers.values()
                if e.show_on_screen
            ]
        self._sync_lock_file()
        still_active = self.list_timers()
        if not still_active:
            self._refresh_activity(deps, "timers_cleared")
        if any_screen:
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(
                    self._post_eink({"action": "sync_timers", "timers": remaining_screen}),
                    name="reachy-timer-eink-cancel-sync",
                )
            except RuntimeError:
                pass
        logger.info("Cancelled %d timer(s); %d still active", len(cancelled), len(still_active))
        return {
            "status": "cancelled" if cancelled else "none_matched",
            "cancelled": cancelled,
            "active_timers": still_active,
            "sleep_locked": bool(still_active),
        }


_MANAGER: TimerManager | None = None
_MANAGER_LOCK = threading.Lock()


def get_timer_manager() -> TimerManager:
    global _MANAGER
    if _MANAGER is None:
        with _MANAGER_LOCK:
            if _MANAGER is None:
                _MANAGER = TimerManager()
    return _MANAGER


def has_active_timers() -> bool:
    return get_timer_manager().has_active_timers()

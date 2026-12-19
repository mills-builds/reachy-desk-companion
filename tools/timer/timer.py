"""Countdown timer tool for Reachy Mini.

Lets the owner set, check, and cancel timers by voice. While any timer is active,
Reachy stays awake (auto-sleep is suppressed), and when the timer expires
Reachy proactively tells the owner out loud.
"""

from __future__ import annotations

import logging
from typing import Any

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies

try:
    from _timer_manager import get_timer_manager
except ImportError:
    import importlib.util
    import os
    import sys

    if "_timer_manager" in sys.modules:
        _mod = sys.modules["_timer_manager"]
    else:
        _mgr_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_timer_manager.py")
        _spec = importlib.util.spec_from_file_location("_timer_manager", _mgr_path)
        assert _spec and _spec.loader
        _mod = importlib.util.module_from_spec(_spec)
        sys.modules["_timer_manager"] = _mod
        _spec.loader.exec_module(_mod)
    get_timer_manager = _mod.get_timer_manager  # type: ignore[attr-defined]

logger = logging.getLogger(__name__)

MAX_TIMER_SECONDS = 24 * 3600


class TimerTool(Tool):
    """Set, list, or cancel countdown timers on Reachy with spoken expiry alerts."""

    name = "timer"
    description = (
        "Set, check/list, or cancel countdown timers on Reachy. "
        "Reachy tracks the timer in the background, stays awake while any timer is running, "
        "and proactively tells the owner out loud when time is up. "
        "Set show_on_screen=true if the owner also asks to show the timer on the e-ink screen."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["set", "list", "cancel"],
                "description": "Action to take: 'set' a new timer, 'list' active timers, or 'cancel' timer(s).",
            },
            "minutes": {
                "type": "number",
                "description": "Timer duration in minutes (e.g. 10, 5, 1.5). Can be combined with hours/seconds.",
            },
            "seconds": {
                "type": "number",
                "description": "Timer duration in seconds (e.g. 30, 5). Can be combined with minutes/hours.",
            },
            "hours": {
                "type": "number",
                "description": "Timer duration in hours (e.g. 1). Can be combined with minutes/seconds.",
            },
            "label": {
                "type": "string",
                "description": "Optional short label for the timer (e.g. 'pasta', 'print check', 'break').",
            },
            "timer_id": {
                "type": "string",
                "description": "Optional timer ID (e.g. 't1') when canceling a specific timer.",
            },
            "show_on_screen": {
                "type": "boolean",
                "description": "Set true if the owner also asked to put/show the timer on the e-ink screen.",
            },
        },
        "required": ["action"],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> dict[str, Any]:
        mgr = get_timer_manager()
        action = str(kwargs.get("action") or "set").strip().lower()
        logger.info("Tool call: timer action=%s kwargs=%s", action, kwargs)

        if action == "list":
            active = mgr.list_timers()
            return {
                "status": "ok",
                "active_timers": active,
                "count": len(active),
                "sleep_locked": bool(active),
            }

        if action == "cancel":
            return mgr.cancel_timers(
                timer_id=kwargs.get("timer_id"),
                label=kwargs.get("label"),
                deps=deps,
            )

        if action == "set":
            hours = float(kwargs.get("hours") or 0)
            minutes = float(kwargs.get("minutes") or 0)
            seconds = float(kwargs.get("seconds") or 0)
            total_s = hours * 3600.0 + minutes * 60.0 + seconds
            if total_s <= 0:
                return {"error": "Timer duration must be greater than 0 (provide minutes, seconds, or hours)."}
            if total_s > MAX_TIMER_SECONDS:
                return {"error": "Timer duration cannot exceed 24 hours."}
            label = str(kwargs.get("label") or "timer").strip() or "timer"
            show_on_screen = bool(kwargs.get("show_on_screen", False))
            return await mgr.set_timer(
                duration_seconds=total_s,
                label=label,
                deps=deps,
                show_on_screen=show_on_screen,
            )

        return {"error": f"Unknown timer action: {action!r}. Use 'set', 'list', or 'cancel'."}

"""screen: put things on the owner's e-ink desk screen by voice ("Reachy, use your screen ...").

The e-paper board is plugged into the owner's Mac. This tool sends the request to the display service
on the Mac (http://127.0.0.1:8770/screen, launchd com.reachy.eink-display), which renders
the screen and drives the board over USB. Nothing is drawn on the robot.

Tool interface from Pollen Robotics' reachy_mini_conversation_app (Apache 2.0).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from typing import Any

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies

logger = logging.getLogger(__name__)

SERVICE_URL = (os.environ.get("REACHY_EINK_URL") or os.environ.get("REACHY_EINK_SERVICE", "http://127.0.0.1:8770")).rstrip("/").removesuffix("/screen")
TIMEOUT_S = 45  # upload + full refresh takes about 8 s; leave room for a retry
_LAST_STORY_SHOWN_AT = 0.0
_LAST_STORY_READ_S = 0.0

ACTIONS = [
    "show_list", "set_list", "add_item", "check_off", "remove_item", "clear_list",
    "draw", "post_note", "show_notes", "clear_notes",
    "set_timer", "remind", "show_timers", "cancel_timers", "day_glance", "show_steps",
    "flashcard", "flashcard_answer", "next_card", "story", "next_scene", "portrait", "idle_clock",
    "clear_screen", "save_tomorrow_list", "utterance",
]
# Tool action -> display service action
MAP = {
    "add_item": "add", "check_off": "check", "remove_item": "remove", "post_note": "note",
    "set_timer": "timer", "day_glance": "day", "flashcard": "flash",
    "flashcard_answer": "flash_answer", "next_card": "flash_next", "next_scene": "story_next",
    "idle_clock": "idle", "clear_screen": "clear", "save_tomorrow_list": "save_tomorrow",
}

SELF_PORTRAIT_RE = re.compile(
    r"\b(self[- ]?portrait|(?:portrait|picture|photo) of (?:you|yourself|reachy))\b", re.I
)
PORTRAIT_WORDS_RE = re.compile(r"\b(portrait|picture of me|photo)\b", re.I)


def _post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    req = urllib.request.Request(
        SERVICE_URL + path, data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
        return json.loads(r.read().decode())


class Screen(Tool):
    """Show lists, notes, steps, drawings and more on the e-ink screen."""

    name = "screen"
    description = (
        "the owner's e-ink desk screen. Use it when the owner says 'use your screen', 'on your screen', or asks to "
        "show, draw, list, note, or clear something on the screen. The result has a short 'say' line to speak. "
        "Actions: show_list (list: today or shopping), set_list (replace a list with items), add_item, "
        "check_off, remove_item, clear_list, draw (subject, e.g. duck or house), "
        "post_note (text), show_notes, clear_notes, set_timer (minutes, label), remind (text, at), show_timers, "
        "cancel_timers, day_glance, flashcard, flashcard_answer, next_card, "
        "story (optional 1-based scene number; starts at 1 or jumps to a page), next_scene (advance one story scene), "
        "portrait (captures a live photo from your camera by default; set self_portrait=true only if the owner asks for a picture of Reachy himself), "
        "idle_clock, clear_screen, save_tomorrow_list (items the owner gives at night for the morning), "
        "utterance (pass the owner's words when unsure). "
        "The screen takes about 8 seconds to refresh. For stories: wait for shown=true BEFORE reading each scene, "
        "speak ONLY the returned 'say' line word for word with no commentary, and by default keep calling "
        "next_scene one scene at a time after finishing each sentence until is_last is true."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ACTIONS},
            "list": {"type": "string", "enum": ["today", "shopping"], "description": "Which list; shopping is the parts list."},
            "item": {"type": "string", "description": "Item text, or words identifying the item to check off or remove."},
            "items": {"type": "array", "items": {"type": "string"}, "description": "Full list contents for set_list or save_tomorrow_list."},
            "subject": {"type": "string", "description": "What to draw, e.g. duck, house, boat."},
            "scene": {"type": "integer", "description": "1-based story scene/page number for story (e.g. 1, 2, 3, 4)."},
            "self_portrait": {"type": "boolean", "description": "Set true only if the owner explicitly asks for a saved picture of Reachy himself; omit or false for a live camera photo."},
            "text": {"type": "string", "description": "Note or reminder text."},
            "minutes": {"type": "number", "description": "Timer length in minutes."},
            "label": {"type": "string", "description": "Timer label."},
            "at": {"type": "string", "description": "Reminder time, e.g. 4 pm."},
            "title": {"type": "string", "description": "Heading for show_steps."},
            "steps": {"type": "array", "items": {"type": "string"}, "description": "Numbered procedure steps for show_steps (non-destructive; does not overwrite Today list)."},
            "force": {"type": "boolean", "description": "Force a full panel refresh even if the frame CRC matches the last sent frame."},
            "user_words": {"type": "string", "description": "the owner's complete spoken sentence."},
        },
        "required": ["action"],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> dict[str, Any]:
        global _LAST_STORY_SHOWN_AT, _LAST_STORY_READ_S
        action = str(kwargs.get("action") or "utterance").strip().lower()
        logger.info("Tool call: screen %s", kwargs)
        words = kwargs.get("user_words") or ""

        # Detect portrait requests even when routed via utterance
        want_portrait = action == "portrait" or (
            action == "utterance" and bool(PORTRAIT_WORDS_RE.search(words) or SELF_PORTRAIT_RE.search(words))
        )
        want_self_portrait = bool(kwargs.get("self_portrait")) or (
            want_portrait and bool(SELF_PORTRAIT_RE.search(words))
        )

        if want_portrait:
            payload: dict[str, Any] = {"action": "portrait"}
            if words:
                payload["user_words"] = words
            if want_self_portrait:
                payload["self_portrait"] = True
            else:
                if not getattr(deps, "camera_enabled", False):
                    logger.warning("screen portrait requested while camera is disabled")
                    return {
                        "error": "camera is disabled",
                        "shown": False,
                        "say": "My camera is off right now, so I can't take a live portrait.",
                    }
                try:
                    jpeg_bytes = await asyncio.to_thread(deps.reachy_mini.media.get_frame_jpeg)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("screen portrait camera capture failed: %s", exc)
                    return {
                        "error": f"camera capture failed: {type(exc).__name__}",
                        "shown": False,
                        "say": "I couldn't grab a picture from my camera right now.",
                    }
                if not jpeg_bytes:
                    logger.warning("screen portrait camera returned no frame")
                    return {
                        "error": "no camera frame available",
                        "shown": False,
                        "say": "I couldn't get a frame from my camera right now.",
                    }
                payload["image_b64"] = base64.b64encode(jpeg_bytes).decode("ascii")
        elif action == "utterance" or action not in ACTIONS:
            if not words:
                return {"error": "unknown screen action", "say": "What should I put on the screen?"}
            payload = {"utterance": words}
        else:
            payload = {"action": MAP.get(action, action)}
            for k in ("list", "item", "items", "subject", "step", "steps", "title", "scene", "text", "minutes", "label", "at", "force"):
                if kwargs.get(k) not in (None, ""):
                    payload[k] = kwargs[k]
            if words:
                payload["user_words"] = words
            if payload["action"] == "save_tomorrow" and "items" not in payload and words:
                payload["text"] = words

        if payload.get("action") == "story_next" and _LAST_STORY_SHOWN_AT > 0:
            remaining = (_LAST_STORY_SHOWN_AT + _LAST_STORY_READ_S) - time.monotonic()
            if remaining > 0:
                await asyncio.sleep(remaining)
        elif payload.get("action") not in ("story", "story_next"):
            _LAST_STORY_SHOWN_AT = 0.0
            _LAST_STORY_READ_S = 0.0

        try:
            res = await asyncio.to_thread(_post, "/screen", payload)
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read().decode("utf-8", errors="replace"))
            except Exception:
                body = {}
            err_msg = body.get("error") or f"HTTP {exc.code}"
            logger.warning("screen service returned HTTP %s: %s", exc.code, err_msg)
            return {
                "error": f"display service error ({exc.code}): {err_msg}",
                "shown": False,
                "say": body.get("say") or "I couldn't put that on the screen.",
            }
        except (urllib.error.URLError, OSError, ValueError) as exc:
            logger.warning("screen service unreachable: %s", exc)
            return {"error": f"display service on the Mac not reachable: {type(exc).__name__}",
                    "shown": False,
                    "say": "I can't reach the screen right now. The Mac display service may be off."}

        shown = bool(res.get("sent"))
        out: dict[str, Any] = {"say": res.get("say", ""), "shown": shown, "action": res.get("action")}
        if res.get("skipped_refresh"):
            out["skipped_refresh"] = True
        if res.get("coalesced"):
            out["coalesced"] = True
        story = res.get("story")
        if isinstance(story, dict):
            out["scene"] = story.get("scene")
            out["total"] = story.get("total")
            out["has_next"] = bool(story.get("has_next"))
            out["is_last"] = bool(story.get("is_last"))
            out["text"] = story.get("text", out["say"])
            if shown:
                words_count = len((out["say"] or "").split())
                if out["has_next"]:
                    _LAST_STORY_SHOWN_AT = time.monotonic()
                    _LAST_STORY_READ_S = max(3.0, min(5.5, words_count * 0.32))
                    out["instruction"] = (
                        f"Scene {out['scene']} of {out['total']} is now on the screen. "
                        "First, speak ONLY the 'say' sentence aloud word for word — do not invent, change, "
                        "or add any intro, transition, or commentary (never say things like 'Here is scene 1' or 'I will keep going'). "
                        "After you finish speaking that sentence, immediately call screen(action='next_scene') ONCE "
                        "to continue the story automatically unless the owner asked to stop or only asked for one specific page."
                    )
                else:
                    _LAST_STORY_SHOWN_AT = 0.0
                    _LAST_STORY_READ_S = 0.0
                    out["instruction"] = (
                        f"Final scene ({out['scene']} of {out['total']}) is now on the screen. "
                        "Speak ONLY the 'say' sentence aloud word for word to finish the story — no extra commentary."
                    )
            else:
                out["instruction"] = "The screen did not confirm the refresh. Tell the owner briefly and do not read ahead."
        if not res.get("ok"):
            out["error"] = res.get("error", "screen request failed")
        elif not shown and (res.get("preview") or res.get("frame_crc")) and res.get("action", {}).get("action") != "save_tomorrow":
            out["warning"] = "rendered but the board did not confirm the refresh"
        return out

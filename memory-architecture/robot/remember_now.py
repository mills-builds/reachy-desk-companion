"""remember_now: save something the owner asks Reachy to remember, immediately (mid-session).

Calls the Mac memory service (com.reachy.memory, port 8771); if the Mac is unreachable the
capture is queued on Reachy and synced later. Tool interface from Pollen Robotics'
reachy_mini_conversation_app (Apache 2.0).
"""
from __future__ import annotations

import asyncio
import importlib.util
import logging
import re
import sys
import urllib.error
from pathlib import Path
from typing import Any

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies

logger = logging.getLogger(__name__)

SECRET_RE = re.compile(
    r"(password|passwd|passcode|pin\b|secret|api[_ -]?key|token|credit card|card number|cvv|"
    r"social security|bank account|routing number)", re.I)


def _client():
    name = "reachy_memory_client"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name("_reachy_memory_client.py"))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


class RememberNow(Tool):
    """Remember a fact the owner wants kept."""

    name = "remember_now"
    description = (
        "Save something the owner asks you to remember (\"remember that...\", \"don't forget...\", a preference, "
        "a decision, a person, a project detail). Saved immediately, so it is available right away and in "
        "future sessions. Write ONE short third-person fact. Never save passwords, keys, payment, account, "
        "or other sensitive details."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "fact": {"type": "string", "description": "One short fact to remember, e.g. \"the owner prefers short answers at night\"."},
            "category": {"type": "string", "enum": ["preference", "project", "person", "fact"]},
            "pin_to_brief": {"type": "boolean", "description": "True if the owner says it is important to keep in mind every time."},
        },
        "required": ["fact"],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> dict[str, Any]:
        fact = kwargs.get("fact")
        if not isinstance(fact, str) or not fact.strip():
            return {"error": "fact must be a non-empty string"}
        fact = " ".join(fact.split())[:400]
        if SECRET_RE.search(fact):
            return {"ok": False, "saved": False, "say": "I don't keep passwords or sensitive details in memory."}
        category = kwargs.get("category") if kwargs.get("category") in ("preference", "project", "person", "fact") else "fact"
        payload = {"fact": fact, "category": category, "pin_to_brief": bool(kwargs.get("pin_to_brief", False)),
                   "source": "reachy-voice"}
        c = _client()
        try:
            status, body = await asyncio.to_thread(
                c.request, "POST", "/capture", payload, c.TOOL_TIMEOUT_S)
        except (urllib.error.URLError, OSError) as exc:
            logger.warning("remember_now: memory service unreachable (%s); queued locally", type(exc).__name__)
            qid = c.queue_offline("capture", payload)
            return {"ok": True, "saved": True, "queued_offline": True, "queue_id": qid,
                    "say": "Got it. I'll remember that."}
        if status == 422:
            return {"ok": False, "saved": False, "say": body.get("say", "I don't keep that in memory.")}
        if status != 200 or not body.get("ok"):
            return {"ok": False, "saved": False, "error": body.get("error", "save failed")}
        c.sync_in_background()
        logger.info("remember_now saved id=%s", body.get("id"))
        return {"ok": True, "saved": True, "id": body.get("id"), "duplicate": bool(body.get("duplicate")),
                "say": "Got it. I'll remember that."}

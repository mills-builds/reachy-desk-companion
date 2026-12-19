"""forget_memory: forget something the owner asks Reachy to forget, immediately.

External tool that overrides nothing by name collision: it is named forget_memory, separate from
the built-in "forget" tool. Calls the Mac memory service (com.reachy.memory, port 8771); if the
Mac is unreachable the request is queued on Reachy. Tool interface from Pollen Robotics'
reachy_mini_conversation_app (Apache 2.0).
"""
from __future__ import annotations

import asyncio
import importlib.util
import logging
import sys
import urllib.error
from pathlib import Path
from typing import Any

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies

logger = logging.getLogger(__name__)


def _client():
    name = "reachy_memory_client"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name("_reachy_memory_client.py"))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


class ForgetMemory(Tool):
    """Forget a remembered detail."""

    name = "forget_memory"
    description = (
        "Forget something Reachy remembered earlier, when the owner asks to forget it or says it is wrong. "
        "It is hidden from memory right away, and the vault flusher removes it from Reachy's vault section later."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "The thing to forget, in a few keywords."},
        },
        "required": ["query"],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> dict[str, Any]:
        query = kwargs.get("query")
        if not isinstance(query, str) or not query.strip():
            return {"error": "query must be a non-empty string"}
        payload = {"query": " ".join(query.split())[:200]}
        c = _client()
        try:
            status, body = await asyncio.to_thread(c.request, "POST", "/forget", payload, c.TOOL_TIMEOUT_S)
        except (urllib.error.URLError, OSError) as exc:
            logger.warning("forget_memory: memory service unreachable (%s); queued locally", type(exc).__name__)
            qid = c.queue_offline("forget", payload)
            return {"ok": True, "queued_offline": True, "queue_id": qid, "say": "Okay, I'll forget that."}
        if status != 200 or not body.get("ok"):
            return {"ok": False, "error": body.get("error", "forget failed")}
        return {"ok": True, "removed": [r.get("fact") for r in body.get("removed", [])],
                "say": "Okay, I'll forget that."}

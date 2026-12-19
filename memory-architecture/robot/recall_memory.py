"""recall_memory: search Reachy's memory (its own vault section plus the read-only wiki) mid-conversation.

Calls the Mac memory service (com.reachy.memory, port 8771). Tool interface from
Pollen Robotics' reachy_mini_conversation_app (Apache 2.0).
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


class RecallMemory(Tool):
    """Look up something the owner said or decided earlier."""

    name = "recall_memory"
    description = (
        "Search Reachy's long-term memory for an older detail: something the owner said, decided, prefers, "
        "or worked on in an earlier session, or a project note. Use ONLY when an older detail is genuinely "
        "needed to answer and it is not already in the memory brief or this conversation. "
        "Returns up to 3 short snippets. If nothing relevant comes back, say you don't remember."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "What to look for, in a few keywords."},
            "scope": {
                "type": "string",
                "enum": ["reachy", "wiki", "all"],
                "description": "reachy = Reachy's own memory only; wiki = the owner's wiki notes only; all = both (default).",
            },
        },
        "required": ["query"],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> dict[str, Any]:
        query = kwargs.get("query")
        if not isinstance(query, str) or not query.strip():
            return {"error": "query must be a non-empty string"}
        scope = kwargs.get("scope") if kwargs.get("scope") in ("reachy", "wiki", "all") else "all"
        c = _client()

        def run():
            return c.request("POST", "/recall", {"query": query.strip()[:300], "scope": scope, "limit": 3},
                             timeout=c.TOOL_TIMEOUT_S)

        try:
            status, body = await asyncio.to_thread(run)
        except (urllib.error.URLError, OSError) as exc:
            logger.warning("recall_memory: memory service unreachable: %s", type(exc).__name__)
            return {"ok": False, "offline": True,
                    "say": "My memory on the Mac isn't reachable right now.", "results": []}
        if status != 200 or not body.get("ok"):
            return {"ok": False, "error": body.get("error", "recall failed"), "results": []}
        results = [{"title": r.get("title"), "updated": r.get("updated"), "snippet": r.get("snippet")}
                   for r in body.get("results", [])]
        logger.info("recall_memory query=%r mode=%s latency_ms=%s count=%d",
                    query[:80], body.get("mode"), body.get("latency_ms"), len(results))
        out = {"ok": True, "results": results, "count": len(results)}
        if not results:
            out["say"] = "I don't have anything saved about that."
        return out

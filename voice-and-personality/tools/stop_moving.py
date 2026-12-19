"""stop_moving: freeze Reachy Mini where he is, right now (external tool, v3).

Cancels every queued or running look / look_at / scan / gesture (including pending closed-loop
correction passes) and holds the current setpoint. Built for the owner's "stop", "stay put", "freeze",
"hold still". Based on Pollen Robotics' reachy_mini_conversation_app tool interface (Apache 2.0).
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies


_LOADER_NAME = "reachy_brains_motion_common_loader"


def _load_common() -> Any:
    """Return the one shared helper module (loaded by path, no sys.path changes).

    A private loader module runs reachy_motion_common once; its load_common() then returns the
    module already registered under the shared name, or itself, so every tool shares one hold state.
    """
    import importlib.util

    loader = sys.modules.get(_LOADER_NAME)
    if loader is None:
        path = Path(__file__).resolve().parent / "reachy_motion_common.py"
        spec = importlib.util.spec_from_file_location(_LOADER_NAME, path)
        assert spec is not None and spec.loader is not None
        loader = importlib.util.module_from_spec(spec)
        sys.modules[_LOADER_NAME] = loader
        try:
            spec.loader.exec_module(loader)
        except Exception:
            sys.modules.pop(_LOADER_NAME, None)
            raise
    return loader.load_common(__file__)


C = _load_common()
logger = logging.getLogger(__name__)


class StopMoving(Tool):
    """Stop all movement immediately and hold still."""

    name = "stop_moving"
    description = (
        "Stop moving NOW and hold still exactly where you are. Cancels any move, scan, look_at or "
        "gesture in progress or waiting. Use for 'stop', 'stay put', 'freeze', 'hold still', 'enough'."
    )
    parameters_schema = {"type": "object", "properties": {}, "required": []}

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> dict[str, Any]:
        logger.info("Tool call: stop_moving")
        try:
            held = C.freeze(deps)
            return {"status": "stopped; holding still here", "pose": C.compact_pose(held)}
        except Exception as exc:  # noqa: BLE001
            logger.exception("stop_moving failed")
            return {"error": f"stop failed: {exc}"}

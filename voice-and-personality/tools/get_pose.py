"""get_pose: proprioception for Reachy Mini (external tool).

Credit: built for the Reachy Mini conversation app by Pollen Robotics / Hugging Face (Apache 2.0).
"""

from __future__ import annotations

import logging
import math
import sys
import time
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


class GetPose(Tool):
    """Report where the head, body and antennas are right now."""

    name = "get_pose"
    description = (
        "Report your current pose in degrees: head yaw in the room and relative to the body (+ left), "
        "head pitch (+ down), head roll, body yaw (+ left), and both antennas. Use it when asked where "
        "you are looking or facing, or before a precise relative move."
    )
    parameters_schema = {"type": "object", "properties": {}, "required": []}

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> dict[str, Any]:
        C.ensure_runtime(deps)
        try:
            pose = C.read_pose(deps.reachy_mini)
        except Exception as exc:  # noqa: BLE001
            return {"error": f"get_pose failed: {type(exc).__name__}: {exc}"}
        out: dict[str, Any] = {"pose": C.compact_pose(pose)}
        held = C.HOLD.held
        if held is not None and C.HOLD.active():
            asked = C.MOTION.target if C.MOTION.target is not None else held
            out["holding"] = C.compact_pose(asked)
            left = C.HOLD.hold_expires - time.monotonic()
            out["hold"] = "until the next move, sleep, or center" if math.isinf(left) else round(max(0.0, left), 1)
        out["face_tracking_on"] = C.tracking_enabled(deps.movement_manager)
        out["signs"] = "yaw + left; pitch + down; roll + top to your right; body yaw + left"
        return out

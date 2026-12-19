"""look: precise head and body posing for Reachy Mini (external tool).

Credit: built for the Reachy Mini conversation app by Pollen Robotics / Hugging Face (Apache 2.0).
Uses the app's public tool API and movement manager; no upstream file is modified.
See reachy_motion_common.py for frames, signs and safe limits.
"""

from __future__ import annotations

import logging
import math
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


class Look(Tool):
    """Point the head and/or turn the body to exact angles."""

    name = "look"
    description = (
        "Move precisely: point your gaze and/or turn your body to exact angles in degrees, then hold "
        "that pose. Signs: yaw + = left, - = right; pitch + = down, - = up; roll + = tilt top of head "
        "to your right; body_yaw + = body left. yaw_deg is where you look in the room (world), unless "
        "frame='body'. relative=true makes the values offsets from where you are now ('a bit more left' "
        "= yaw_deg 10, relative true). Large turns are split between body and head automatically. "
        "return_to_center=true returns head and body to straight ahead. Always use this when asked to "
        "look, turn, or move to a direction or angle."
    )
    needs_response = True
    parameters_schema = {
        "type": "object",
        "properties": {
            "yaw_deg": {"type": "number", "description": "Gaze yaw in degrees, + left, - right. Absolute unless relative=true."},
            "pitch_deg": {"type": "number", "description": "Head pitch in degrees, + down, - up. Range -30 (up) to +35 (down)."},
            "roll_deg": {"type": "number", "description": "Head roll in degrees, + tilts top toward your right. Range -20 to 20."},
            "body_yaw_deg": {"type": "number", "description": "Body yaw in degrees, + left, - right, range -140 to 140. Independent of the head."},
            "relative": {"type": "boolean", "description": "True if the values are offsets from the current pose."},
            "frame": {"type": "string", "enum": ["world", "body"], "description": "world (default): yaw_deg is direction in the room. body: yaw_deg is relative to where the body faces."},
            "head_mode": {"type": "string", "enum": ["with_body", "world_lock"], "description": "When only body_yaw_deg is given: with_body (default) turns the gaze with the body; world_lock keeps the head looking where it was."},
            "duration_s": {"type": "number", "description": "Seconds for the move, 0.3 to 6. Default scales with distance. Longer if needed to stay under the speed cap."},
            "hold_s": {"type": "number", "description": "Leave unset to keep the pose until the next move, sleep, or return_to_center (default). A number holds that many seconds (max 120) and then eases back to rest. 0 = do not hold."},
            "return_to_center": {"type": "boolean", "description": "True to go back to straight ahead (head and body centered) and release the hold."},
            "x_mm": {"type": "number", "description": "Head shift forward (+) / backward (-), mm, -5 to 5."},
            "y_mm": {"type": "number", "description": "Head shift left (+) / right (-), mm, -5 to 5."},
            "z_mm": {"type": "number", "description": "Head shift down (-), mm, -20 to 0. Upward shifts are not safe in every head pose, so they are limited to 0."},
        },
        "required": [],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> dict[str, Any]:
        C.ensure_runtime(deps)
        try:
            async with C.MOTION_LOCK:
                return await run_look(deps, kwargs)
        except C.Preempted:
            logger.info("look cancelled: replaced by a newer motion request or stop")
            return {"status": "cancelled: a newer move or a stop replaced this one"}
        except Exception as exc:  # noqa: BLE001
            logger.exception("look failed")
            return {"error": f"look failed: {type(exc).__name__}: {exc}"}


ANGLE_KEYS = ("yaw_deg", "pitch_deg", "roll_deg", "body_yaw_deg", "x_mm", "y_mm", "z_mm",
              "antenna_right_deg", "antenna_left_deg")


async def run_look(deps: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    logger.info("Tool call: look %s", {k: v for k, v in kwargs.items()})
    mm = deps.movement_manager
    relative = C.as_bool(kwargs.get("relative"), False)
    # v3: a move that interrupts one still travelling starts from the live setpoint, and relative
    # body turns from where the body really is; otherwise plan from the requested (held) pose.
    current = C.start_pose(deps, measured=relative)
    centering = C.as_bool(kwargs.get("return_to_center"), False)
    has_angle = any(C.num(kwargs.get(k)) is not None for k in ANGLE_KEYS)
    if not has_angle and not centering:
        return {"error": "Nothing to move: give yaw_deg, pitch_deg, roll_deg, body_yaw_deg or return_to_center.",
                "current_pose": current.as_dict()}

    plan = C.plan_look(current, dict(kwargs))
    if plan.refused:
        C.log_motion({"event": "look_refused", "args": {k: v for k, v in kwargs.items()}, "why": plan.refused})
        return {"status": "not moved", "why": plan.refused, "now": C.compact_pose(C.read_pose(deps.reachy_mini))}
    target = plan.target
    hold_default = 0.0 if centering and not has_angle else C.HOLD_PERSIST
    hold_s = C.num(kwargs.get("hold_s"))
    hold_s = hold_default if hold_s is None else hold_s
    if centering and not has_angle:
        # keep face tracking paused through the centering move (it resumes after the move ends)
        C.clear_hold(mm, resume=False)
        hold_s = 0.0
    duration = C.num(kwargs.get("duration_s"))
    await C.goto_pose(deps, target, duration, hold_s)
    reached = C.read_pose(deps.reachy_mini)
    err = C.pose_error(target, reached)
    result: dict[str, Any] = {
        "status": "moved",
        "asked_for": C.compact_pose(target),
        "now": C.compact_pose(reached),
    }
    if plan.notes:
        result["adjustments"] = plan.notes
    if plan.clamped:
        result["status"] = "moved, but limited to the safe range"
    if max(abs(v) for v in err.values()) > 5.0:
        result["status"] = "moved, but not exactly to the requested pose"
        result["off_by"] = {k: v for k, v in err.items() if abs(v) > 2.0}
    return result

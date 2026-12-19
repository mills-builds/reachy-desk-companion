"""look_at: visual servoing for Reachy Mini (external tool).

Takes a still, asks a Gemini vision model where the described target is (normalized 0-1000 point),
converts the offset to yaw/pitch with the camera intrinsics, moves, and re-snaps once to confirm.
Snapshots stay on the robot except for the on-demand stills sent to Gemini, which the owner approved
for Reachy only (2026-12-15).

Credit: built for the Reachy Mini conversation app by Pollen Robotics / Hugging Face (Apache 2.0).
"""

from __future__ import annotations

import asyncio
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

LOCATE_SCHEMA = {
    "type": "object",
    "properties": {
        "found": {"type": "boolean"},
        "point": {"type": "array", "items": {"type": "number"},
                  "description": "[y, x] of the target center, normalized 0-1000 (y down, x right)"},
        "box": {"type": "array", "items": {"type": "number"},
                "description": "[ymin, xmin, ymax, xmax], normalized 0-1000"},
        "description": {"type": "string"},
    },
    "required": ["found", "description"],
}

CENTERED_DEG = 4.0


class LookAt(Tool):
    """Turn to center a described object in the camera view."""

    name = "look_at"
    description = (
        "Look directly at a named thing, e.g. 'the yellow piece', 'the cup' or 'the owner's face': take a "
        "picture, find it, turn your body to face it and center it, then check once. Use this whenever "
        "the owner says 'look at X' or 'just look at it'. If it is not in view, use scan, then look_at."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "target": {"type": "string", "description": "What to look at, in words."},
            "confirm": {"type": "boolean", "description": "Re-snap once after moving to check centering and correct. Default true."},
        },
        "required": ["target"],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> dict[str, Any]:
        C.ensure_runtime(deps)
        try:
            async with C.MOTION_LOCK:
                return await run_look_at(deps, kwargs)
        except C.Preempted:
            logger.info("look_at cancelled: replaced by a newer motion request or stop")
            return {"status": "cancelled: a newer move or a stop replaced this one"}
        except Exception as exc:  # noqa: BLE001
            logger.exception("look_at failed")
            return {"error": f"look_at failed: {type(exc).__name__}: {exc}"}


def locate_prompt(target: str) -> str:
    return (
        "You see one image from a robot's camera. Find this target: " + repr(target) + ". "
        "If it is visible, return found=true and point=[y, x], the center of the target, normalized "
        "0-1000 where y=0 is the top and x=0 is the left edge, plus box=[ymin, xmin, ymax, xmax]. "
        "If it is not visible, return found=false. Always give a short description of what you see. "
        "If several things match, pick the most prominent one."
    )


def target_point(data: dict[str, Any]) -> tuple[float, float] | None:
    """Return (x, y) normalized 0-1000 from Gemini output (point is [y, x]; box is [ymin, xmin, ymax, xmax])."""
    pt = data.get("point")
    if isinstance(pt, list) and len(pt) == 2:
        y, x = C.num(pt[0]), C.num(pt[1])
        if x is not None and y is not None:
            return x, y
    box = data.get("box")
    if isinstance(box, list) and len(box) == 4:
        vals = [C.num(v) for v in box]
        if all(v is not None for v in vals):
            return (vals[1] + vals[3]) / 2.0, (vals[0] + vals[2]) / 2.0
    return None


async def locate(deps: Any, target: str) -> dict[str, Any]:
    jpeg, snap_pose = await C.stable_snapshot(deps)
    if not jpeg:
        return {"ok": False, "error": "no camera frame available"}
    size = C.jpeg_size(jpeg) or (1280, 720)
    res = await C.preemptible(C.gemini_vision_json(locate_prompt(target), [jpeg], LOCATE_SCHEMA))
    if not res.get("ok"):
        return res
    data = res["data"] if isinstance(res["data"], dict) else {}
    out = {"ok": True, "found": C.as_bool(data.get("found"), False), "description": data.get("description", ""),
           "size": size, "latency_s": res.get("latency_s")}
    pt = target_point(data)
    if out["found"] and pt is not None:
        x, y = pt
        out["point_norm"] = [round(x, 1), round(y, 1)]
        gy, gp = C.image_point_to_gaze(x / 1000.0 * size[0], y / 1000.0 * size[1], size[0], size[1], snap_pose)
        out["gaze_deg"] = (gy, gp)
        out["offset_deg"] = (gy - snap_pose.head_yaw, gp - snap_pose.pitch)
    else:
        out["found"] = False
    return out


async def turn_to_gaze(deps: Any, yaw: float, pitch: float) -> Any:
    cur = C.start_pose(deps)
    plan = C.plan_look(cur, C.face_target_args(yaw, pitch))
    if not plan.refused:
        await C.goto_pose(deps, plan.target, None, C.HOLD_PERSIST)
    return plan


async def run_look_at(deps: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    target = str(kwargs.get("target") or "").strip()
    if not target:
        return {"error": "look_at needs a target description"}
    confirm = C.as_bool(kwargs.get("confirm"), True)
    logger.info("Tool call: look_at %r confirm=%s", target, confirm)

    first = await locate(deps, target)
    if not first.get("ok"):
        return {"error": f"could not see: {first.get('error')}"}
    if not first["found"]:
        return {"status": "not found in current view", "seen": first.get("description"),
                "hint": "Use scan to search around, or ask the owner where it is."}
    dyaw, dpitch = first["offset_deg"]
    steps = [{"seen_at_norm": first["point_norm"], "turn_yaw_deg": round(dyaw, 1), "turn_pitch_deg": round(dpitch, 1)}]
    plan = await turn_to_gaze(deps, *first["gaze_deg"])
    if plan.refused:
        return {"status": "not moved", "why": plan.refused, "seen": first.get("description")}
    result: dict[str, Any] = {"target": target, "seen": first.get("description"), "steps": steps}
    if plan.notes:
        result["adjustments"] = plan.notes

    if confirm:
        await C.msleep(0.3)
        second = await locate(deps, target)
        if second.get("ok") and second["found"]:
            ey, ep = second["offset_deg"]
            if max(abs(ey), abs(ep)) > CENTERED_DEG:
                plan2 = await turn_to_gaze(deps, *second["gaze_deg"])
                if plan2.refused:
                    steps.append({"confirm_at_norm": second["point_norm"], "not_corrected": plan2.refused})
                    result["status"] = "moved toward target; final correction not possible"
                    result["reached_pose"] = C.compact_pose(C.read_pose(deps.reachy_mini))
                    return result
                steps.append({"confirm_at_norm": second["point_norm"], "correction_yaw_deg": round(ey, 1),
                              "correction_pitch_deg": round(ep, 1)})
                result["status"] = "looked at target, corrected once"
            else:
                steps.append({"confirm_at_norm": second["point_norm"], "centered": True})
                result["status"] = "looking at target, centered"
        elif second.get("ok"):
            result["status"] = "moved toward target, but could not see it on the confirmation picture"
        else:
            result["status"] = "moved toward target; confirmation picture failed"
    else:
        result["status"] = "moved toward target"
    result["reached_pose"] = C.compact_pose(C.read_pose(deps.reachy_mini))
    return result

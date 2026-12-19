"""scan: look around with stills for Reachy Mini (external tool).

Sweeps several gaze directions (body + head), takes one still at each, and lets a Gemini vision
model answer where something is or what is around. Returns the room direction (world yaw) where
the target was found, and can turn to it. Also supports a short burst of stills for motion.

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

SCAN_SCHEMA = {
    "type": "object",
    "properties": {
        "found": {"type": "boolean"},
        "image_index": {"type": "integer", "description": "1-based index of the image where the target is clearest"},
        "point": {"type": "array", "items": {"type": "number"}, "description": "[y, x] normalized 0-1000 in that image"},
        "answer": {"type": "string", "description": "Short answer to the question"},
    },
    "required": ["found", "answer"],
}
MAX_VIEWS = 7


class Scan(Tool):
    """Look around and answer where something is or what is around."""

    name = "scan"
    description = (
        "Look around: sweep several directions across the room, take a picture at each, and answer "
        "a question such as 'where is the yellow piece?' or 'what is around you?'. Returns the "
        "direction (degrees, + left) where the target was found and turns to it by default. "
        "Set burst=true to take a few pictures in a row from the current view to judge motion. "
        "Return to the starting pose afterwards unless told to turn to the target."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "question": {"type": "string", "description": "What to look for or answer."},
            "views": {"type": "integer", "description": "Number of directions, 2 to 7. Default 5."},
            "range_deg": {"type": "number", "description": "Half-width of the sweep in degrees, default 90 (so -90 to +90)."},
            "turn_to_target": {"type": "boolean", "description": "Turn to face the found target. Default true when a target is found."},
            "burst": {"type": "boolean", "description": "Take 3 pictures about 0.5 s apart from the current view instead of sweeping."},
        },
        "required": ["question"],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> dict[str, Any]:
        C.ensure_runtime(deps)
        try:
            async with C.MOTION_LOCK:
                return await run_scan(deps, kwargs)
        except C.Preempted:
            logger.info("scan cancelled: replaced by a newer motion request or stop")
            return {"status": "cancelled: a newer move or a stop replaced this one"}
        except Exception as exc:  # noqa: BLE001
            logger.exception("scan failed")
            return {"error": f"scan failed: {type(exc).__name__}: {exc}"}


def sweep_angles(start_yaw: float, views: int, half_range: float) -> list[float]:
    """World gaze yaws from left to right across start_yaw +- half_range, clamped to reachable."""
    views = int(C.clamp(views, 2, MAX_VIEWS))
    reach = C.MAX_BODY_YAW + C.MAX_REL_YAW
    left = C.clamp(start_yaw + half_range, -reach, reach)
    right = C.clamp(start_yaw - half_range, -reach, reach)
    step = (left - right) / (views - 1)
    return [left - i * step for i in range(views)]


async def run_scan(deps: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    question = str(kwargs.get("question") or "").strip() or "What is around you?"
    logger.info("Tool call: scan %s", kwargs)
    if C.as_bool(kwargs.get("burst"), False):
        return await run_burst(deps, question)

    views = int(C.num(kwargs.get("views")) or 5)
    half = C.num(kwargs.get("range_deg"))
    # +-170 at most: +-180 is one direction (behind me), and my body cannot turn through the back
    half = 90.0 if half is None else C.clamp(half, 15.0, 170.0)
    start = C.start_pose(deps)
    # not holding anything: the start is the idle/breathing pose, so go back to rest afterwards
    start_was_rest = C.is_rest(start) or not (C.HOLD.active() and C.HOLD.held is not None)
    angles = sweep_angles(start.head_yaw, views, half)

    shots: list[tuple[Any, bytes]] = []  # (pose at snapshot, jpeg)
    for a in angles:
        plan = C.plan_look(C.start_pose(deps), {"yaw_deg": a})
        await C.goto_pose(deps, plan.target, None, 45.0)  # hold through the vision call (about 30 s)
        await C.msleep(0.25)
        jpeg, shot_pose = await C.stable_snapshot(deps)
        if jpeg:
            shots.append((shot_pose, jpeg))
    if not shots:
        await C.goto_pose(deps, start, None, 0.0 if start_was_rest else C.HOLD_PERSIST)
        return {"error": "no camera frames during scan"}

    listing = "; ".join(f"image {i + 1}" for i in range(len(shots)))
    prompt = (
        f"A robot turned to {len(shots)} directions and took one picture at each, in order. {listing}. "
        f"Question: {question}. If the question asks where something is and it is visible, set found=true, "
        "image_index to the image where it is clearest, and point=[y, x] normalized 0-1000 in that image. "
        "Otherwise found=false. In the answer, say which image each thing is in (e.g. 'in image 2'); do NOT "
        "use the words left or right, because the images are from the robot's point of view and the robot "
        "works out directions itself."
    )
    res = await C.preemptible(C.gemini_vision_json(prompt, [j for _, j in shots], SCAN_SCHEMA, timeout_s=30.0))
    out: dict[str, Any] = {"views": [{"image": i + 1, "yaw_deg": round(p_.head_yaw, 1),
                                      "where_from_my_body": C.body_relative_phrase(p_.head_yaw, start.body_yaw)}
                                     for i, (p_, _) in enumerate(shots)],
                           "direction_frame": "my own body as it faced when the scan started (my left/right)"}
    if not res.get("ok"):
        await C.goto_pose(deps, start, None, 0.0 if start_was_rest else C.HOLD_PERSIST)
        out["error"] = f"vision failed: {res.get('error')}"
        return out
    data = res["data"] if isinstance(res["data"], dict) else {}
    out["answer"] = data.get("answer", "")
    found = C.as_bool(data.get("found"), False)
    raw_idx = C.num(data.get("image_index"))
    idx = int(raw_idx) if raw_idx is not None else None
    turn = C.as_bool(kwargs.get("turn_to_target"), True)
    if found and isinstance(idx, int) and 1 <= idx <= len(shots):
        view_pose, jpeg = shots[idx - 1]
        size = C.jpeg_size(jpeg) or (1280, 720)
        pt = data.get("point")
        # Orientation-aware: rotate the camera ray by the head pose held at that snapshot.
        target_yaw, target_pitch = view_pose.head_yaw, view_pose.pitch
        if isinstance(pt, list) and len(pt) == 2 and C.num(pt[0]) is not None and C.num(pt[1]) is not None:
            target_yaw, target_pitch = C.image_point_to_gaze(
                float(pt[1]) / 1000.0 * size[0], float(pt[0]) / 1000.0 * size[1], size[0], size[1], view_pose)
        out["found_direction_deg"] = round(target_yaw, 1)
        out["found_in_image"] = idx
        if turn:
            cur = C.start_pose(deps)
            # face it squarely: body turns to the target, head straight on the body (fixes the 6:2x PM
            # result of body -109.5 with the head still twisted 25 deg)
            plan = C.plan_look(cur, C.face_target_args(target_yaw, target_pitch))
            if plan.refused:
                # e.g. a wide sweep ended far right and the target is far left: go back to where the
                # scan started, then turn from there (never sit on a timed view hold)
                await C.goto_pose(deps, start, None, C.HOLD_PERSIST)
                plan = C.plan_look(start, C.face_target_args(target_yaw, target_pitch))
            if plan.refused:
                out["turned_to_target"] = False
                out["returned_to_start"] = True
                out["why_not_turned"] = plan.refused
                out["where_relative_to_my_body"] = C.body_relative_phrase(target_yaw, C.read_pose(deps.reachy_mini).body_yaw)
                return out
            await C.goto_pose(deps, plan.target, None, C.HOLD_PERSIST)
            out["turned_to_target"] = True
            now = C.read_pose(deps.reachy_mini)
            out["reached_pose"] = C.compact_pose(now)
            for v, (p_, _) in zip(out["views"], shots):
                v["where_from_my_body"] = C.body_relative_phrase(p_.head_yaw, now.body_yaw)
            out["direction_frame"] = "my own body as it faces now, after turning (my left/right)"
            out["where_relative_to_my_body"] = (C.body_relative_phrase(target_yaw, now.body_yaw)
                                                + " (I have turned to face it)")
            out["next"] = "call look_at with the target's name to center it exactly"
            return out
        out["where_relative_to_my_body"] = C.body_relative_phrase(target_yaw, start.body_yaw)
        out["turned_to_target"] = False
        await C.goto_pose(deps, start, None, 0.0 if start_was_rest else C.HOLD_PERSIST)
        out["returned_to_start"] = True
        return out
    if found:
        # The model said it saw the target but did not name a usable image: stay put and say so.
        out["found"] = True
        out["error"] = "target reported as found but no valid image_index was returned; did not turn"
        return out
    await C.goto_pose(deps, start, None, 0.0 if start_was_rest else C.HOLD_PERSIST)
    out["returned_to_start"] = True
    return out


async def run_burst(deps: Any, question: str) -> dict[str, Any]:
    frames = []
    for i in range(3):
        jpeg = await asyncio.to_thread(C.snapshot_jpeg, deps)
        if jpeg:
            frames.append(jpeg)
        if i < 2:
            await C.msleep(0.5)
    if not frames:
        return {"error": "no camera frames"}
    prompt = (f"These {len(frames)} pictures were taken about 0.5 s apart, in order, from a robot camera. "
              f"Question: {question}. Set found=true if something is moving or changing. Short answer.")
    res = await C.preemptible(C.gemini_vision_json(prompt, frames, SCAN_SCHEMA))
    if not res.get("ok"):
        return {"error": f"vision failed: {res.get('error')}"}
    data = res["data"] if isinstance(res["data"], dict) else {}
    return {"answer": data.get("answer", ""), "frames": len(frames)}

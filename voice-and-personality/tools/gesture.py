"""gesture: short named motion primitives for Reachy Mini (external tool).

Credit: built for the Reachy Mini conversation app by Pollen Robotics / Hugging Face (Apache 2.0).
Expressive emotions and dances stay with the stock play_emotion / dance tools; this tool only adds
plain communicative motions (nod, shake, tilt, point, sweep, antennas).
"""

from __future__ import annotations

import logging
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

GESTURES = ["nod", "shake_head", "tilt_curious", "point", "sweep", "perk_antennas", "droop_antennas",
            "wiggle_antennas", "reset_antennas"]
ANTENNA_GESTURES = {"perk_antennas", "droop_antennas", "wiggle_antennas", "reset_antennas"}


class Gesture(Tool):
    """Play a short named motion."""

    name = "gesture"
    description = (
        "Play a short motion: nod (yes), shake_head (no), tilt_curious (head tilt to one side), "
        "point (turn head and body to face a direction: direction_deg, + left, and hold), "
        "sweep (slowly look left then right then back, to look around), perk_antennas, "
        "droop_antennas, wiggle_antennas, reset_antennas. For expressive emotions or dances use "
        "play_emotion or dance instead."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "enum": GESTURES},
            "direction_deg": {"type": "number", "description": "For point: direction in the room, + left, - right."},
            "amplitude_deg": {"type": "number", "description": "Optional size of the motion in degrees."},
            "side": {"type": "string", "enum": ["left", "right"], "description": "For tilt_curious: which way to tilt. Default right."},
        },
        "required": ["name"],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> dict[str, Any]:
        C.ensure_runtime(deps)
        name = str(kwargs.get("name") or "").strip().lower()
        if name != "point" and (C.MOTION.busy > 0 or C.travelling()):
            # v3: a nod or shake must not cancel the look/scan it accompanies (latest-wins), nor start
            # from a pose the robot has not reached yet
            return {"status": "skipped: still moving, so the gesture was not played"}
        try:
            async with C.MOTION_LOCK:
                return await run_gesture(deps, kwargs)
        except C.Preempted:
            logger.info("gesture cancelled: replaced by a newer motion request or stop")
            return {"status": "cancelled: a newer move or a stop replaced this one"}
        except Exception as exc:  # noqa: BLE001
            logger.exception("gesture failed")
            return {"error": f"gesture failed: {type(exc).__name__}: {exc}"}


def _with(p: Any, **kw: Any) -> Any:
    q = p.copy()
    for k, v in kw.items():
        setattr(q, k, v)
    return q


async def run_gesture(deps: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    name = str(kwargs.get("name") or "").strip().lower()
    if name not in GESTURES:
        return {"error": f"unknown gesture {name!r}; choose one of {', '.join(GESTURES)}"}
    logger.info("Tool call: gesture %s %s", name, kwargs)
    # Start from the held commanded pose if one is held, otherwise from the last commanded pose.
    holding = C.HOLD.active()
    base = C.start_pose(deps) if name == "point" else C.planning_pose(deps)
    cmd_base = C.held_command()  # compensated pose actually held, so gestures keep the correction
    remaining_hold = max(0.0, C.HOLD.hold_expires - time.monotonic()) if holding else 0.0
    amp = C.num(kwargs.get("amplitude_deg"))
    mm = deps.movement_manager
    listening = bool(getattr(mm, "_is_listening", False))
    # Keep holding the pose afterwards if a look pose was being held.
    hold_after = (remaining_hold if remaining_hold > 0 else 0.0) if holding else 0.0  # keep a timed hold timed

    if name == "point":
        d = C.num(kwargs.get("direction_deg"))
        if d is None:
            return {"error": "point needs direction_deg (+ left, - right)"}
        plan = C.plan_look(base, {"yaw_deg": d})
        if plan.refused:
            return {"status": "not moved", "why": plan.refused}
        target = plan.target
        target.pitch = base.pitch
        await C.goto_pose(deps, target, None, C.HOLD_PERSIST)
        out = {"status": f"pointing toward {target.head_yaw:.0f} degrees", "reached_pose": C.compact_pose(C.read_pose(deps.reachy_mini))}
        if plan.notes:
            out["adjustments"] = plan.notes
        return out

    kf: list[tuple[float, Any]] = [(0.0, cmd_base if cmd_base is not None else base)]
    end = base.copy()
    if name == "nod":
        a = C.clamp(amp if amp is not None else 15.0, 3.0, 25.0)
        down = C.clamp(base.pitch + a, -C.PITCH_UP_MAX, C.PITCH_DOWN_MAX)
        # do not nod deeper than the current head twist is safe at (else in_envelope swings it sideways)
        while down > base.pitch and abs(base.rel_yaw) > C.max_rel_for_pitch(down):
            down -= 0.5
        up = C.clamp(base.pitch - a * 0.5, -C.PITCH_UP_MAX, C.PITCH_DOWN_MAX)
        t = 0.0
        for _ in range(2):
            t += 0.35; kf.append((t, _with(base, pitch=down)))
            t += 0.35; kf.append((t, _with(base, pitch=up)))
        t += 0.3; kf.append((t, base))
    elif name == "shake_head":
        a = C.clamp(amp if amp is not None else 20.0, 5.0, 30.0)
        left = C.clamp(base.rel_yaw + a, -C.MAX_REL_YAW, C.MAX_REL_YAW)
        right = C.clamp(base.rel_yaw - a, -C.MAX_REL_YAW, C.MAX_REL_YAW)
        t = 0.0
        for rel in (left, right, left, right):
            t += 0.3; kf.append((t, _with(base, head_yaw=base.body_yaw + rel)))
        t += 0.3; kf.append((t, base))
    elif name == "tilt_curious":
        a = C.clamp(amp if amp is not None else 18.0, 5.0, C.MAX_ROLL)
        sign = -1.0 if str(kwargs.get("side") or "right").lower() == "left" else 1.0
        kf.append((0.6, _with(base, roll=sign * a)))
        kf.append((2.1, _with(base, roll=sign * a)))
        kf.append((2.7, base))
    elif name == "sweep":
        a = C.clamp(amp if amp is not None else 60.0, 15.0, 120.0)
        left = C.plan_look(base, {"yaw_deg": base.head_yaw + a}).target
        right = C.plan_look(base, {"yaw_deg": base.head_yaw - a}).target
        kf += [(1.5, left), (2.0, left), (4.0, right), (4.5, right), (6.0, base)]
    elif name in ANTENNA_GESTURES:
        r0, l0 = base.antennas
        if name == "perk_antennas":
            kf.append((0.4, _with(base, antennas=(0.0, 0.0))))
        elif name == "droop_antennas":
            kf.append((0.5, _with(base, antennas=(-90.0, 90.0))))
        elif name == "reset_antennas":
            kf.append((0.4, _with(base, antennas=(-10.0, 10.0))))
        else:
            t = 0.0
            for _ in range(3):
                t += 0.2; kf.append((t, _with(base, antennas=(40.0, -40.0))))
                t += 0.2; kf.append((t, _with(base, antennas=(-40.0, 40.0))))
            t += 0.2; kf.append((t, _with(base, antennas=(r0, l0))))
        end = kf[-1][1]

    # Gestures return to their base pose; if nothing was held, ease on to rest afterwards only when
    # the base itself is not rest is handled by the move; when a pose was held, hold it again.
    if cmd_base is not None:
        kf = [(t, C.shift_like(p, base, cmd_base)) for t, p in kf]
    kf = [kf[0]] + [(t, C.in_envelope(p)) for t, p in kf[1:]]  # IK margin at steep pitch
    await C.play_keyframes(deps, kf, hold_after, correct=False)
    out = {"status": f"played {name}", "reached_pose": C.compact_pose(C.read_pose(deps.reachy_mini))}
    if name in ANTENNA_GESTURES and listening:
        out["note"] = ("Antennas are frozen by the app while it is listening, so this antenna motion "
                       "may only show after listening ends.")
    return out

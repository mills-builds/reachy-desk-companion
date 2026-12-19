"""reachy_motion_common: shared helpers for Reachy's precise movement and vision tools.

Not a tool itself. The conversation app loads external tools by file name
(<REACHY_MINI_EXTERNAL_TOOLS_DIRECTORY>/<tool_name>.py) and only registers the tool names
listed in the profile, so this helper is never loaded as a tool. look.py, get_pose.py,
gesture.py, look_at.py and scan.py load it by path from their own directory, so every tool
file shares ONE module object (one pose-hold state, one camera model).

Upstream credit: built for the Reachy Mini conversation app by Pollen Robotics and Hugging Face
(Apache License 2.0, https://github.com/pollen-robotics/reachy_mini_conversation_app). It uses the
app's public tool API (Tool, ToolDependencies, movement_manager.queue_move) and the Reachy Mini SDK
(reachy_mini.utils.create_head_pose). No upstream file is modified by this module.

Frames and signs (Reachy Mini: x forward, y left, z up):
  head yaw   + = turn left,  - = turn right        (WORLD frame: 0 = the robot base front)
  head pitch + = look down,  - = look up
  head roll  + = tilt the top of the head toward the robot's own right shoulder
  body yaw   + = rotate the body left              (independent of the head)
  relative head yaw = head yaw (world) - body yaw  (how far the head is twisted on the body)
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import importlib.util
import json
import logging
import math
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

# One motion tool at a time, and the newest request wins: Gemini can emit several tool calls in a
# row, and each runs as its own task. Older ones cancel themselves instead of queueing up.
class Preempted(Exception):
    """Raised inside a motion tool when a newer move, scan, look_at or stop has replaced it."""


MY_EPOCH: contextvars.ContextVar[int] = contextvars.ContextVar("reachy_brains_motion_epoch", default=-1)


class _LatestWinsLock:
    """Motion lock with latest-wins semantics (v3, after the 6:24 PM backlog of queued body turns).

    Entering bumps the motion epoch, which makes every older motion tool raise Preempted at its next
    checkpoint (msleep, command_move, preemptible). The new tool then waits only for the old one to
    unwind (milliseconds), and if an even newer call arrived meanwhile it gives up at once instead
    of running late. So at most one motion runs, and it is always the most recent request.
    """

    def __init__(self) -> None:
        # a plain flag polled every 10 ms (not asyncio.Lock): the waiter must notice a newer request
        # while it waits, and the lock must not bind to one event loop
        self._held = False

    def locked(self) -> bool:
        return self._held

    async def __aenter__(self) -> "_LatestWinsLock":
        epoch = MOTION.new_epoch()
        MY_EPOCH.set(epoch)
        MOTION.begin()
        try:
            while self._held:
                if MOTION.epoch != epoch:
                    raise Preempted("a newer motion request arrived before this one started")
                await asyncio.sleep(0.01)
            if MOTION.epoch != epoch:
                raise Preempted("a newer motion request arrived before this one started")
        except BaseException:
            MOTION.end()
            raise
        self._held = True
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self._held = False
        MOTION.end()


MOTION_LOCK = _LatestWinsLock()

MODULE_NAME = "reachy_brains_motion_common"


def load_common(tool_file: str) -> Any:
    """Return the single shared helper module, loading it from the tool's own directory."""
    mod = sys.modules.get(MODULE_NAME)
    if mod is not None:
        return mod
    # If this file was imported under its own name, reuse that module object so there is one hold state.
    path = Path(tool_file).resolve().parent / "reachy_motion_common.py"
    for other in list(sys.modules.values()):
        f = getattr(other, "__file__", None)
        if other is not sys.modules.get(__name__) and f and Path(f).resolve() == path:
            sys.modules[MODULE_NAME] = other
            return other
    if Path(__file__).resolve() == path and __name__ != MODULE_NAME:
        sys.modules[MODULE_NAME] = sys.modules[__name__]
        return sys.modules[__name__]
    path = Path(tool_file).resolve().parent / "reachy_motion_common.py"
    spec = importlib.util.spec_from_file_location(MODULE_NAME, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[MODULE_NAME] = mod
    spec.loader.exec_module(mod)
    return mod


# --------------------------------------------------------------------------- limits
# Measured on this robot's kinematics (reachy_mini 1.16.0 AnalyticalKinematics, the daemon's own
# "IK error" condition = joints None/NaN), 5 degree grids, see tests/results_ik_nan_grid.txt.
# Hard reachable envelope (roll 0): relative yaw about +-65..70 at moderate pitch; pitch up to -45
# at small yaw; pitch down fails from +55 at yaw 0 and from +50 at |yaw| >= 15; roll +-35 ok with
# |yaw| <= 40 and pitch 0. Body yaw: IK accepts +-180, SDK safe limit 160.
# The tools stay well inside that envelope:
MAX_REL_YAW = 40.0        # |head yaw - body yaw|, degrees
PITCH_UP_MAX = 30.0       # most negative pitch allowed (looking up), degrees
PITCH_DOWN_MAX = 35.0     # most positive pitch allowed (looking down), degrees
MAX_ROLL = 20.0
MAX_BODY_YAW = 140.0      # SDK safe limit is 160; 6:24 PM test: commanded -150 stopped at -139..-140
MAX_ANTENNA = 150.0       # antennas have no published limit; keep well inside a full turn
HEAD_SPLIT_REL = 30.0     # auto-split keeps the head within this of the body when it can
TRANSLATION_LIMITS_MM = {"x": 5.0, "y": 5.0, "z_up": 0.0, "z_down": 20.0}  # 1-degree combined-pose IK grid incl. corners: xy +-6 failed 18 of 5.9M at rel yaw ~+-40, pitch 35, roll ~+-20 with x/y +-6; xy +-5 gave 0

DEFAULT_HOLD_S = 20.0
HOLD_PERSIST = math.inf  # v2: a look pose is held until the next move, center, or sleep
MAX_HOLD_S = 120.0
MIN_DURATION_S = 0.3
MAX_DURATION_S = 6.0
SPEED_DEG_PER_S = 60.0    # default duration grows with the largest joint travel at this rate


WOBBLE_SAFE_PITCH = 26.0  # above this pitch (down), speech wobble can push the head out of IK reach


def max_rel_for_pitch(pitch: float) -> float:
    """Largest safe |head yaw - body yaw| at this pitch, with margin for the speech wobble.

    tests/ik_wobble_probe.py: commanded pose + daemon speech offsets (yaw 11, pitch 7, roll 3 deg,
    x/y 3 mm, z 2 mm) first fails at |rel| 37 for pitch 27, 27 at 30, 16 at 33, 6 at 35. This rule
    stays about 2 deg inside that. 6:25:56 PM IK errors: pitch ~35 with rel 30.
    """
    if pitch <= WOBBLE_SAFE_PITCH:
        return MAX_REL_YAW
    return max(5.0, MAX_REL_YAW - 3.7 * (pitch - WOBBLE_SAFE_PITCH) - 2.0)


def clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else hi if v > hi else v


def num(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def as_bool(v: Any, default: bool = False) -> bool:
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    s = str(v).strip().lower()
    if s in ("true", "yes", "1", "on"):
        return True
    if s in ("false", "no", "0", "off", ""):
        return False
    return default


def wrap_deg(a: float) -> float:
    return (a + 180.0) % 360.0 - 180.0


# --------------------------------------------------------------------------- pose
@dataclass
class Pose:
    """Full pose in degrees (translations in mm)."""

    head_yaw: float = 0.0     # world frame
    pitch: float = 0.0
    roll: float = 0.0
    body_yaw: float = 0.0
    antennas: tuple[float, float] = (0.0, 0.0)  # (right, left), degrees here
    x: float = 0.0
    y: float = 0.0
    z: float = 0.0

    @property
    def rel_yaw(self) -> float:
        return wrap_deg(self.head_yaw - self.body_yaw)

    def copy(self) -> "Pose":
        return Pose(self.head_yaw, self.pitch, self.roll, self.body_yaw, tuple(self.antennas), self.x, self.y, self.z)

    def as_dict(self) -> dict[str, Any]:
        return {
            "head_yaw_world_deg": round(self.head_yaw, 1),
            "head_yaw_relative_to_body_deg": round(self.rel_yaw, 1),
            "head_pitch_deg": round(self.pitch, 1),
            "head_roll_deg": round(self.roll, 1),
            "body_yaw_deg": round(self.body_yaw, 1),
            "right_antenna_deg": round(self.antennas[0], 1),
            "left_antenna_deg": round(self.antennas[1], 1),
            "head_x_mm": round(self.x, 1),
            "head_y_mm": round(self.y, 1),
            "head_z_mm": round(self.z, 1),
        }


def read_pose(robot: Any) -> Pose:
    """Read the present pose from the SDK (FK of present joints, present body yaw and antennas)."""
    from reachy_mini.utils.rotation import Rotation

    pose = np.asarray(robot.get_current_head_pose(), dtype=np.float64)
    head_joints, antennas = robot.get_current_joint_positions()
    roll, pitch, yaw = Rotation.from_matrix(pose[:3, :3]).as_euler("xyz", degrees=True)
    x, y, z = (float(v) * 1000.0 for v in pose[:3, 3])
    body = math.degrees(float(head_joints[0]))
    # as_euler returns (-180, 180]; a gaze at e.g. world +185 (body 150) would read as -175.
    # The head is never more than ~70 deg from the body, so unwrap against the body yaw.
    yaw = body + wrap_deg(float(yaw) - body)
    return Pose(
        head_yaw=float(yaw),
        pitch=float(pitch),
        roll=float(roll),
        body_yaw=body,
        antennas=(math.degrees(float(antennas[0])), math.degrees(float(antennas[1]))),
        x=x, y=y, z=z,
    )


def pose_to_matrix(p: Pose) -> np.ndarray:
    from reachy_mini.utils import create_head_pose

    return np.asarray(
        create_head_pose(x=p.x, y=p.y, z=p.z, roll=p.roll, pitch=p.pitch, yaw=p.head_yaw, degrees=True, mm=True),
        dtype=np.float64,
    )


# --------------------------------------------------------------------------- planning
@dataclass
class Plan:
    target: Pose
    notes: list[str] = field(default_factory=list)
    clamped: bool = False
    refused: str | None = None


def pick_absolute_yaw(yaw: float, current: Pose) -> float:
    """Which equivalent of an absolute direction (yaw, yaw +- 360) to aim for.

    The nearest equivalent if I can reach it (|c| <= 180). Otherwise the reachable equivalent, as
    long as my body would not have to swing more than 180 deg to get there. Otherwise the nearest
    one (plan_look then stops at the edge of my reach instead of spinning back the long way).
    """
    reach = MAX_BODY_YAW + MAX_REL_YAW
    cands = sorted((yaw - 360.0, yaw, yaw + 360.0), key=lambda c: abs(c - current.head_yaw))
    if abs(cands[0]) <= reach + 1e-6:
        return cands[0]
    for c in cands[1:]:
        if abs(c) <= reach + 1e-6 and abs(c - current.body_yaw) - MAX_REL_YAW <= 180.0:
            return c
    return cands[0]


def plan_look(current: Pose, args: dict[str, Any]) -> Plan:
    """Turn look arguments into a safe absolute target pose.

    args (all optional, degrees):
      yaw_deg        world gaze yaw, + left. With frame="body" it is measured from the body's facing.
      pitch_deg      + down
      roll_deg       + top toward robot's right
      body_yaw_deg   body yaw (+ left), independent of the head
      frame          "world" (default) or "body"
      relative       true: yaw/pitch/roll/body_yaw_deg/translations/antennas are offsets from now
      head_mode      when ONLY the body is turned: "with_body" (default, head keeps its angle on
                     the body so the gaze turns with it) or "world_lock" (head keeps looking the
                     same world direction while the body turns)
      x_mm, y_mm, z_mm, antenna_right_deg, antenna_left_deg
      return_to_center  true with no angles: everything back to 0
    """
    notes: list[str] = []
    clamped = False
    t = current.copy()
    relative = as_bool(args.get("relative"), False)
    frame = str(args.get("frame") or "world").strip().lower()
    head_mode = str(args.get("head_mode") or "with_body").strip().lower()

    yaw = num(args.get("yaw_deg"))
    pitch = num(args.get("pitch_deg"))
    roll = num(args.get("roll_deg"))
    body = num(args.get("body_yaw_deg"))
    if as_bool(args.get("return_to_center"), False) and yaw is None and pitch is None and roll is None and body is None:
        yaw, pitch, roll, body = 0.0, 0.0, 0.0, 0.0
        relative = False
        frame = "world"
        for k in ("x_mm", "y_mm", "z_mm"):
            args = dict(args)
            args.setdefault(k, 0.0)

    body_target = current.body_yaw
    refused: str | None = None
    if body is not None:
        body_target = current.body_yaw + body if relative else body
        b = clamp(body_target, -MAX_BODY_YAW, MAX_BODY_YAW)
        if b != body_target:
            notes.append(f"body yaw {body_target:.0f} is past my +-{MAX_BODY_YAW:.0f} deg limit; stopped at {b:.0f}")
            clamped = True
        if abs(b - current.body_yaw) > 180.0:
            # The short way passes behind me, outside my body range; the long way is a swing of more
            # than 180 deg (the 6:24 PM -150 -> +150 spin). Refuse instead of swinging.
            refused = (f"my body faces {current.body_yaw:.0f} deg; reaching {b:.0f} deg the short way is "
                       f"past my +-{MAX_BODY_YAW:.0f} deg limit and the long way would swing "
                       f"{abs(b - current.body_yaw):.0f} deg, so I did not move")
            b = current.body_yaw
        body_target = b

    if yaw is not None:
        if frame == "body":
            want_world = body_target + (current.rel_yaw + yaw if relative else yaw)
        elif relative:
            want_world = current.head_yaw + yaw
        else:
            want_world = yaw
            # Second-review fix: an absolute direction can be given past +-180 (e.g. -170 == 190).
            # Pick the equivalent angle that needs the least turn from where the head is now.
            want_world = pick_absolute_yaw(yaw, current)
        reach = MAX_BODY_YAW + MAX_REL_YAW
        if abs(want_world) > reach + 1e-9:
            notes.append(f"gaze {want_world:.0f} deg is past my reach; stopped at {math.copysign(reach, want_world):.0f}")
            want_world = math.copysign(reach, want_world)
            clamped = True
        if body is None and frame != "body":
            # auto-split: keep the body where it is unless the head would twist too far from it
            if abs(want_world - current.body_yaw) > MAX_REL_YAW:
                body_target = clamp(want_world - math.copysign(HEAD_SPLIT_REL, want_world - current.body_yaw),
                                    -MAX_BODY_YAW, MAX_BODY_YAW)
                notes.append(f"large turn split: body to {body_target:.0f}, head the rest")
        head_world = want_world
    elif body is not None:
        if head_mode == "world_lock":
            head_world = current.head_yaw
            notes.append("head kept looking the same direction while the body turned")
        else:
            head_world = body_target + current.rel_yaw
    else:
        head_world = current.head_yaw

    rel = head_world - body_target
    if abs(rel) > MAX_REL_YAW + 1e-9:
        if body is None and frame != "body":
            new_body = clamp(head_world - math.copysign(MAX_REL_YAW, rel), -MAX_BODY_YAW, MAX_BODY_YAW)
            notes.append(f"body moved to {new_body:.0f} so the head is not twisted past {MAX_REL_YAW:.0f} deg")
            body_target = new_body
            rel = head_world - body_target
        if abs(rel) > MAX_REL_YAW + 1e-9:
            head_world = body_target + math.copysign(MAX_REL_YAW, rel)
            notes.append(f"head yaw limited to {head_world:.0f} (at most {MAX_REL_YAW:.0f} deg from the body)")
            clamped = True

    t.head_yaw = head_world
    t.body_yaw = body_target

    if pitch is not None:
        p = current.pitch + pitch if relative else pitch
        pc = clamp(p, -PITCH_UP_MAX, PITCH_DOWN_MAX)
        if pc != p:
            notes.append(f"pitch {p:.0f} limited to {pc:.0f}")
            clamped = True
        t.pitch = pc
    if roll is not None:
        r = current.roll + roll if relative else roll
        rc = clamp(r, -MAX_ROLL, MAX_ROLL)
        if rc != r:
            notes.append(f"roll {r:.0f} limited to {rc:.0f}")
            clamped = True
        t.roll = rc

    for key, attr in (("x_mm", "x"), ("y_mm", "y"), ("z_mm", "z")):
        v = num(args.get(key))
        if v is None:
            continue
        val = getattr(current, attr) + v if relative else v
        if attr == "z":
            c = clamp(val, -TRANSLATION_LIMITS_MM["z_down"], TRANSLATION_LIMITS_MM["z_up"])
        else:
            lim = TRANSLATION_LIMITS_MM[attr]
            c = clamp(val, -lim, lim)
        if c != val:
            notes.append(f"{attr} {val:.0f} mm limited to {c:.0f} mm")
            clamped = True
        setattr(t, attr, c)

    # Second-review fix: x/y/z carried over from the current pose (e.g. breathing z up to +5 mm)
    # are kept inside the probed-safe translation box even when no translation was requested.
    t.x = clamp(t.x, -TRANSLATION_LIMITS_MM["x"], TRANSLATION_LIMITS_MM["x"])
    t.y = clamp(t.y, -TRANSLATION_LIMITS_MM["y"], TRANSLATION_LIMITS_MM["y"])
    t.z = clamp(t.z, -TRANSLATION_LIMITS_MM["z_down"], TRANSLATION_LIMITS_MM["z_up"])

    ants = list(current.antennas)
    for idx, key in ((0, "antenna_right_deg"), (1, "antenna_left_deg")):
        v = num(args.get(key))
        if v is None:
            continue
        val = ants[idx] + v if relative else v
        c = clamp(val, -MAX_ANTENNA, MAX_ANTENNA)
        if c != val:
            notes.append(f"{key} limited to {c:.0f}")
            clamped = True
        ants[idx] = c
    t.antennas = (ants[0], ants[1])
    # wobble margin at steep down pitch: limit the head twist and drop side shifts. Sized for the
    # pitch actually commanded (sag compensation can add up to 12 deg down), not just the request.
    try:
        steeper = max(0.0, -bias_for(t)["pitch"])
    except Exception:  # noqa: BLE001
        steeper = 0.0
    lim = max_rel_for_pitch(min(PITCH_DOWN_MAX, t.pitch + steeper))
    rel_now = wrap_deg(t.head_yaw - t.body_yaw)
    if abs(rel_now) > lim + 1e-9:
        if body is None and frame != "body":
            nb = clamp(t.head_yaw - math.copysign(lim, rel_now), -MAX_BODY_YAW, MAX_BODY_YAW)
            t.body_yaw = nb
        rel2 = wrap_deg(t.head_yaw - t.body_yaw)
        if abs(rel2) > lim + 1e-9:
            t.head_yaw = t.body_yaw + math.copysign(lim, rel2)
            clamped = True
        notes.append(f"head twist kept within {lim:.0f} deg of the body at pitch {t.pitch:.0f} (reachability margin)")
    if t.pitch > WOBBLE_SAFE_PITCH:
        t.x, t.y = 0.0, 0.0
    if refused is None and abs(t.body_yaw - current.body_yaw) > 180.0:
        refused = (f"that would swing my body {abs(t.body_yaw - current.body_yaw):.0f} deg the long way "
                   f"(from {current.body_yaw:.0f} to {t.body_yaw:.0f}); the short way is past my limit, so I did not move")
    if refused is not None:
        t = current.copy()
    plan = Plan(t, notes, clamped)
    plan.refused = refused
    return plan


def default_duration(a: Pose, b: Pose) -> float:
    travel = max(
        abs(wrap_deg(b.head_yaw - a.head_yaw)),
        abs(b.pitch - a.pitch),
        abs(b.roll - a.roll),
        abs(b.body_yaw - a.body_yaw),
        abs(b.antennas[0] - a.antennas[0]),
        abs(b.antennas[1] - a.antennas[1]),
    )
    return clamp(travel / SPEED_DEG_PER_S, 0.6, 3.0)


# --------------------------------------------------------------------------- moves
def minimum_jerk(p: float) -> float:
    p = clamp(p, 0.0, 1.0)
    return p * p * p * (10.0 - 15.0 * p + 6.0 * p * p)


def _lerp(a: float, b: float, s: float) -> float:
    return a + (b - a) * s


def interp_pose(a: Pose, b: Pose, s: float) -> Pose:
    return Pose(
        head_yaw=_lerp(a.head_yaw, b.head_yaw, s),
        pitch=_lerp(a.pitch, b.pitch, s),
        roll=_lerp(a.roll, b.roll, s),
        body_yaw=_lerp(a.body_yaw, b.body_yaw, s),
        antennas=(_lerp(a.antennas[0], b.antennas[0], s), _lerp(a.antennas[1], b.antennas[1], s)),
        x=_lerp(a.x, b.x, s), y=_lerp(a.y, b.y, s), z=_lerp(a.z, b.z, s),
    )


def evaluate_pose(p: Pose) -> tuple[Any, Any, float]:
    return (
        pose_to_matrix(p),
        np.array([math.radians(p.antennas[0]), math.radians(p.antennas[1])], dtype=np.float64),
        math.radians(p.body_yaw),
    )


REST_ANTENNAS_DEG = (-10.0, 10.0)  # app REST_ANTENNAS (-0.1745, 0.1745 rad)
RETURN_SPEED_DEG_PER_S = 30.0      # gentle ease back to rest after a hold ends
MAX_AVG_SPEED_DEG_PER_S = 90.0     # cap on PEAK speed of any commanded segment (second review)
MIN_JERK_PEAK_FACTOR = 1.875       # minimum-jerk peak speed / average speed


def rest_pose() -> Pose:
    return Pose(antennas=REST_ANTENNAS_DEG)


def is_rest(p: Pose) -> bool:
    return (abs(p.head_yaw) < 1.0 and abs(p.pitch) < 1.0 and abs(p.roll) < 1.0 and abs(p.body_yaw) < 1.0
            and abs(p.x) < 1.0 and abs(p.y) < 1.0 and abs(p.z) < 1.0)


class KeyframeMove:
    """Movement-manager move: minimum-jerk through keyframes, hold, then ease back to rest.

    Timeline: motion through keyframes (ends at motion_end) -> hold the last keyframe for hold_s ->
    (if the held pose is not rest) minimum-jerk ease to rest. Returning to rest inside this move
    matters: when a move ends with the body turned and nothing is queued, the app starts breathing,
    whose body_yaw output is always 0 (moves.py BreathingMove), which would snap the body.

    duration is dynamic: the manager re-reads it every tick. If another primary move gets queued
    behind this one during the hold or the return (e.g. dance, play_emotion, move_head), the hold
    ends now so the queued move starts without waiting.

    The app only queues objects that are instances of reachy_mini.motion.move.Move
    (moves.py _handle_command "queue_move"), so make_move() builds a subclass of it.
    """

    def __init__(self, keyframes: list[tuple[float, Pose]], hold_s: float = 0.0, return_to_rest: bool = True,
                 manager: Any = None) -> None:
        assert len(keyframes) >= 1
        self.keyframes = [(float(t), p.copy()) for t, p in keyframes]
        self._motion_end = self.keyframes[-1][0]
        self.hold_s = max(0.0, float(hold_s))
        last = self.keyframes[-1][1]
        self.return_s = 0.0
        if return_to_rest and not is_rest(last):
            travel = max(abs(last.head_yaw), abs(last.pitch), abs(last.roll), abs(last.body_yaw))
            self.return_s = clamp(travel / RETURN_SPEED_DEG_PER_S, 1.0, 5.0)
        self._manager = manager
        self.released_early = False
        self.started_at: float | None = None
        self.finished = False

    @property
    def motion_end(self) -> float:
        return self._motion_end

    @property
    def hold_end(self) -> float:
        return self._motion_end + self.hold_s

    @property
    def duration(self) -> float:
        full = self.hold_end + self.return_s
        if self.released_early:
            return self._motion_end
        mm = self._manager
        if mm is not None and self.hold_s + self.return_s > 0:
            try:
                # Second-review fix: the app reads payload.duration right after appending this move to
                # move_queue (moves.py _handle_command "queue_move"), before it is current. Only give up
                # the hold once this move is the current one, its motion has finished, and a DIFFERENT
                # move is waiting behind it.
                st = getattr(mm, "state", None)
                current = getattr(st, "current_move", None) if st is not None else getattr(mm, "current", None)
                if current is self:
                    started = getattr(st, "move_start_time", None) if st is not None else getattr(mm, "start_t", None)
                    if started is not None and time.monotonic() - float(started) >= self._motion_end:
                        if any(m is not self for m in list(mm.move_queue)):
                            self.released_early = True
                            return self._motion_end
            except Exception:  # noqa: BLE001
                pass
        return full

    def pose_at(self, t: float) -> Pose:
        kf = self.keyframes
        if t <= kf[0][0]:
            return kf[0][1].copy()
        for (t0, p0), (t1, p1) in zip(kf, kf[1:]):
            if t <= t1:
                if t1 <= t0:
                    return p1.copy()
                return interp_pose(p0, p1, minimum_jerk((t - t0) / (t1 - t0)))
        last = kf[-1][1]
        if t <= self.hold_end or self.return_s <= 0:
            return last.copy()
        u = (t - self.hold_end) / self.return_s
        return interp_pose(last, rest_pose_like(last), minimum_jerk(u))

    def evaluate(self, t: float) -> tuple[Any, Any, float]:
        if self.started_at is None:
            self.started_at = time.monotonic()
        return evaluate_pose(self.pose_at(t))


def rest_pose_like(p: Pose) -> Pose:
    """Rest head/body, keeping the antenna positions the move ended with."""
    return Pose(antennas=tuple(p.antennas))


_MOVE_CLASS: Any = None


def make_move(keyframes: list[tuple[float, Pose]], hold_s: float = 0.0, return_to_rest: bool = True,
              manager: Any = None) -> Any:
    """Build a KeyframeMove that is a real reachy_mini Move subclass (required by the app's queue)."""
    global _MOVE_CLASS
    if _MOVE_CLASS is None:
        from reachy_mini.motion.move import Move

        class _KeyframeMoveImpl(KeyframeMove, Move):  # type: ignore[misc]
            pass

        _MOVE_CLASS = _KeyframeMoveImpl
    return _MOVE_CLASS(keyframes, hold_s=hold_s, return_to_rest=return_to_rest, manager=manager)


# --------------------------------------------------------------------------- hold state
class HoldState:
    """Tracks the pose a look is holding, the move that holds it, and face tracking paused for it."""

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.held: Pose | None = None
        self.hold_expires: float = 0.0
        self.tracking_paused = False
        self.timer: threading.Timer | None = None
        self.manager: Any = None
        self.generation = 0
        self.move: Any = None

    def active(self) -> bool:
        """True while a commanded pose is held AND our move is still the one playing.

        If something else cleared the queue (stop_emotion, stop_dance, go_to_sleep, a dance), our
        move is no longer current and the hold is over.
        """
        if self.held is None or time.monotonic() >= self.hold_expires:
            return False
        mm = self.manager
        mv = self.move
        if mm is not None and mv is not None:
            state = getattr(mm, "state", None)
            current = getattr(state, "current_move", None) if state is not None else None
            queue = getattr(mm, "move_queue", None)
            pending = False
            try:
                pending = queue is not None and mv in queue
            except Exception:  # noqa: BLE001  (deque mutated by the worker thread)
                pending = False
            if state is not None and current is not mv and not pending:
                # allow a short grace period right after queueing (command handled asynchronously)
                started = getattr(mv, "queued_at", None)
                if started is None or time.monotonic() - started > 0.5:
                    return False
            if getattr(mv, "released_early", False):
                return False
        return True


HOLD = HoldState()


def tracking_enabled(mm: Any) -> bool:
    # Private flag of the app's MovementManager (moves.py); absent on older apps -> False.
    return bool(getattr(mm, "_head_tracking", False))


def pause_tracking(mm: Any) -> bool:
    if tracking_enabled(mm):
        mm.set_head_tracking(False)
        HOLD.tracking_paused = True
        logger.info("face tracking paused for a commanded move")
        return True
    return False


def resume_tracking(mm: Any) -> bool:
    """Turn face tracking back on only if we paused it and nobody changed it since."""
    if HOLD.tracking_paused:
        HOLD.tracking_paused = False
        if tracking_enabled(mm):
            return False  # someone turned it on again already
        try:
            mm.set_head_tracking(True)
            logger.info("face tracking resumed")
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not resume head tracking: %s", exc)
    return False


def _release_hold(generation: int) -> None:
    with HOLD.lock:
        if generation != HOLD.generation:
            return  # a newer hold replaced this one after the timer had already fired
        mm = HOLD.manager
        HOLD.held = None
        HOLD.timer = None
        if mm is not None:
            resume_tracking(mm)


def _start_hold_watcher(generation: int) -> None:
    """Persistent holds have no release timer; watch until the hold ends and then resume tracking."""
    def watch() -> None:
        while True:
            time.sleep(0.5)
            with HOLD.lock:
                if generation != HOLD.generation:
                    return
            if not HOLD.active():
                with HOLD.lock:
                    if generation != HOLD.generation:
                        return
                    mm = HOLD.manager
                    HOLD.held = None
                    HOLD.move = None
                    if mm is not None:
                        resume_tracking(mm)
                return
    t = threading.Thread(target=watch, daemon=True, name="reachy-hold-watch")
    t.start()


def set_hold(mm: Any, pose: Pose | None, hold_until_s: float, move: Any = None) -> None:
    """Record a hold lasting hold_until_s from now (motion + hold). pose None / 0 ends the hold."""
    with HOLD.lock:
        HOLD.manager = mm
        HOLD.generation += 1
        if HOLD.timer is not None:
            HOLD.timer.cancel()
            HOLD.timer = None
        if pose is None or hold_until_s <= 0:
            HOLD.held = None
            HOLD.move = None
            return
        HOLD.held = pose.copy()
        HOLD.move = move
        HOLD.hold_expires = time.monotonic() + hold_until_s
        if math.isinf(hold_until_s):
            _start_hold_watcher(HOLD.generation)
            return  # persistent hold: no release timer
        HOLD.timer = threading.Timer(hold_until_s + 0.05, _release_hold, args=(HOLD.generation,))
        HOLD.timer.daemon = True
        HOLD.timer.start()


def clear_hold(mm: Any, resume: bool = True) -> None:
    """End the hold. resume=False keeps face tracking paused (the caller resumes it later)."""
    with HOLD.lock:
        HOLD.generation += 1
        if HOLD.timer is not None:
            HOLD.timer.cancel()
            HOLD.timer = None
        HOLD.held = None
        HOLD.move = None
        if resume:
            resume_tracking(mm)


def commanded_pose(deps: Any) -> Pose:
    """Start pose for a new move: the last pose the manager commanded, else the measured pose."""
    mm = deps.movement_manager
    try:
        last = mm.get_status().get("last_commanded_pose") or {}
        head = last.get("head")
        if head is not None:
            from reachy_mini.utils.rotation import Rotation

            m = np.asarray(head, dtype=np.float64)
            roll, pitch, yaw = Rotation.from_matrix(m[:3, :3]).as_euler("xyz", degrees=True)
            body = math.degrees(float(last.get("body_yaw") or 0.0))
            ants = last.get("antennas") or (0.0, 0.0)
            return Pose(
                head_yaw=body + wrap_deg(float(yaw) - body), pitch=float(pitch), roll=float(roll), body_yaw=body,
                antennas=(math.degrees(float(ants[0])), math.degrees(float(ants[1]))),
                x=float(m[0, 3]) * 1000.0, y=float(m[1, 3]) * 1000.0, z=float(m[2, 3]) * 1000.0,
            )
    except Exception:  # noqa: BLE001
        pass
    return read_pose(deps.reachy_mini)


def _current_is_our_hold(mm: Any) -> bool:
    try:
        st = getattr(mm, "state", None)
        cur = getattr(st, "current_move", None) if st is not None else getattr(mm, "current", None)
        return cur is not None and isinstance(cur, KeyframeMove) and not list(mm.move_queue)
    except Exception:  # noqa: BLE001
        return False


def command_move(deps: Any, move: Any, append: bool = False) -> None:
    checkpoint()  # a replaced (stale) request must never queue a move
    mm = deps.movement_manager
    try:
        mm.set_moving_state(move.motion_end)  # refresh activity first: no breathing in a clear/queue gap
    except Exception:  # noqa: BLE001
        pass
    if not (append and _current_is_our_hold(mm)):
        mm.clear_move_queue()
    move.queued_at = time.monotonic()
    mm.queue_move(move)


def travel_deg(a: Pose, b: Pose) -> float:
    return max(abs(b.head_yaw - a.head_yaw), abs(b.pitch - a.pitch), abs(b.roll - a.roll), abs(b.body_yaw - a.body_yaw))


def limit_speed(keyframes: list[tuple[float, Pose]]) -> list[tuple[float, Pose]]:
    """Stretch segments so no segment averages more than MAX_AVG_SPEED_DEG_PER_S."""
    out = [keyframes[0]]
    shift = 0.0
    for (t0, p0), (t1, p1) in zip(keyframes, keyframes[1:]):
        seg = t1 - t0
        need = MIN_JERK_PEAK_FACTOR * travel_deg(p0, p1) / MAX_AVG_SPEED_DEG_PER_S
        if seg < need:
            shift += need - seg
        out.append((t1 + shift, p1))
    return out


async def play_keyframes(deps: Any, keyframes: list[tuple[float, Pose]], hold_s: float, wait: bool = True,
                         return_to_rest: bool = True, keep_tracking_paused: bool | None = None,
                         correct: bool = True) -> Any:
    """Queue a keyframe move (replacing queued/playing moves) and optionally wait for the motion.

    Face tracking is paused while the move runs or holds, and resumed when the hold ends.
    """
    checkpoint()  # a replaced request must not pause tracking or touch the hold
    hold_s = math.inf if math.isinf(float(hold_s)) else clamp(float(hold_s), 0.0, MAX_HOLD_S)
    mm = deps.movement_manager
    keyframes = limit_speed(keyframes)
    pause_tracking(mm)
    move = make_move(keyframes, hold_s=hold_s, return_to_rest=return_to_rest, manager=mm)
    command_move(deps, move)
    MOTION.note_move(move, move.motion_end)
    end_of_hold = move.hold_end
    if hold_s > 0:
        set_hold(mm, keyframes[-1][1], end_of_hold, move)
    else:
        set_hold(mm, None, 0.0)
        # resume tracking after the motion (and its return) ends
        HOLD.manager = mm
        if HOLD.tracking_paused:
            gen = HOLD.generation
            t = threading.Timer(move.duration + 0.1, _resume_if_same, args=(gen,))
            t.daemon = True
            t.start()
    if wait:
        await msleep(move.motion_end + 0.25)
    return move


def _resume_if_same(generation: int) -> None:
    with HOLD.lock:
        if generation == HOLD.generation and HOLD.manager is not None:
            resume_tracking(HOLD.manager)


async def goto_pose(deps: Any, target: Pose, duration: float | None, hold_s: float, return_to_rest: bool = True,
                    correct: bool = True) -> Pose:
    checkpoint()  # a replaced request must not overwrite MOTION.target/command
    start = commanded_pose(deps)
    # keep the start pose inside the probed-safe translation box (breathing can offset z)
    start.x = clamp(start.x, -TRANSLATION_LIMITS_MM["x"], TRANSLATION_LIMITS_MM["x"])
    start.y = clamp(start.y, -TRANSLATION_LIMITS_MM["y"], TRANSLATION_LIMITS_MM["y"])
    start.z = clamp(start.z, -TRANSLATION_LIMITS_MM["z_down"], TRANSLATION_LIMITS_MM["z_up"])
    if duration is None:
        d = default_duration(start, target)
    else:
        d = clamp(float(duration), MIN_DURATION_S, MAX_DURATION_S)
        d = max(d, MIN_JERK_PEAK_FACTOR * travel_deg(start, target) / MAX_AVG_SPEED_DEG_PER_S)  # peak-speed cap
    use_cl = correct and math.isinf(hold_s) and not is_rest(target)
    # start from the learned compensation so the first attempt is already close (also for timed holds)
    cmd = _apply_bias(target, bias_for(target)) if correct and not is_rest(target) else target
    MOTION.command = cmd.copy()
    # remember the requested pose whenever a pose is held, so the next plan starts from what was
    # asked for, not from the compensated command (review 4 C1: scan views re-applied the bias)
    MOTION.target = target.copy() if (math.isinf(hold_s) or hold_s > 0) and not is_rest(target) else None
    await play_keyframes(deps, [(0.0, start), (d, cmd)], hold_s, return_to_rest=return_to_rest)
    if use_cl:
        await closed_loop_correct(deps, target, hold_s)
    return start


def ensure_runtime(deps: Any) -> None:
    """Install the camera gate and the speech-gesture guard once per process (idempotent)."""
    try:
        install_camera_gate(deps.reachy_mini)
    except Exception:  # noqa: BLE001
        pass
    try:
        install_gesture_guard(deps.movement_manager)
    except Exception:  # noqa: BLE001
        pass


def planning_pose(deps: Any) -> Pose:
    """Pose to plan the next move from: the held pose if we are holding one, else the last commanded pose.

    The measured pose includes servo sag, breathing offsets and face-tracking corrections, so
    planning relative moves from it accumulates error (second-review finding). The measured pose is
    still used to report what was reached.
    """
    try:
        if HOLD.active() and HOLD.held is not None and HOLD.manager is deps.movement_manager:
            # v2: the held keyframe is the compensated command; plan from the pose that was asked for
            if MOTION.target is not None:
                t = MOTION.target.copy()
                t.antennas = tuple(HOLD.held.antennas)
                return t
            return HOLD.held.copy()
    except Exception:  # noqa: BLE001
        pass
    p = commanded_pose(deps)
    # idle breathing can offset the head; keep planned starts inside the probed-safe box
    p.x = clamp(p.x, -TRANSLATION_LIMITS_MM["x"], TRANSLATION_LIMITS_MM["x"])
    p.y = clamp(p.y, -TRANSLATION_LIMITS_MM["y"], TRANSLATION_LIMITS_MM["y"])
    p.z = clamp(p.z, -TRANSLATION_LIMITS_MM["z_down"], TRANSLATION_LIMITS_MM["z_up"])
    return p


def pose_error(commanded: Pose, reached: Pose) -> dict[str, float]:
    return {
        "head_yaw_deg": round(wrap_deg(reached.head_yaw - commanded.head_yaw), 1),
        "pitch_deg": round(reached.pitch - commanded.pitch, 1),
        "roll_deg": round(reached.roll - commanded.roll, 1),
        "body_yaw_deg": round(wrap_deg(reached.body_yaw - commanded.body_yaw), 1),
    }


# --------------------------------------------------------------------------- camera model
# Wireless Reachy Mini camera (daemon /api/camera/specs): default 1280x720, crop_factor 1.0.
# Calibration K at 3840x2592: fx 2001.81, fy 2003.08. The SDK scales fx by 1280/3840 and fy by
# 720/2592 (camera_base.set_resolution -> scale_intrinsics), giving fx 667.3, fy 556.4.
# If the 720p mode is really a 16:9 crop of the full-width sensor, fy would be 667.3 instead.
# Override with REACHY_CAM_FX / REACHY_CAM_FY (pixels at 1280x720) after measuring.
CAM_FX_DEFAULT = 2001.8076426486707 * 1280.0 / 3840.0
# fy defaults to fx (square pixels): 720p is assumed to be a 16:9 crop/scale of the sensor, so the
# vertical scale-by-height value (556) would be wrong. Still unverified; measure and set REACHY_CAM_FY.
CAM_FY_DEFAULT = CAM_FX_DEFAULT


def camera_intrinsics(width: int, height: int) -> tuple[float, float, float, float]:
    fx = float(os.environ.get("REACHY_CAM_FX") or CAM_FX_DEFAULT) * width / 1280.0
    fy = float(os.environ.get("REACHY_CAM_FY") or CAM_FY_DEFAULT) * height / 720.0
    return fx, fy, width / 2.0, height / 2.0


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    if len(data) < 4 or data[0:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        seg_len = int.from_bytes(data[i + 2:i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            return int.from_bytes(data[i + 7:i + 9], "big"), int.from_bytes(data[i + 5:i + 7], "big")
        i += 2 + seg_len
    return None


def pixel_offset_to_angles(u: float, v: float, width: int, height: int) -> tuple[float, float]:
    """Image point (pixels, u right, v down) -> (delta yaw, delta pitch) in degrees.

    Image right = robot's right = negative yaw. Image down = positive pitch.
    Pinhole model; lens distortion is not corrected, so points near the edges carry a few
    degrees of error, which the confirm snapshot corrects.
    """
    fx, fy, cx, cy = camera_intrinsics(width, height)
    dyaw = -math.degrees(math.atan((u - cx) / fx))
    dpitch = math.degrees(math.atan((v - cy) / fy))
    return dyaw, dpitch


def image_point_to_gaze(u: float, v: float, width: int, height: int, pose: "Pose") -> tuple[float, float]:
    """Image point -> absolute (world yaw, pitch) the head must take to center that point.

    Builds the camera ray in the head frame (x forward, y left, z up): (1, -(u-cx)/fx, -(v-cy)/fy),
    rotates it by the head orientation at the moment of the snapshot (so head pitch and roll are
    accounted for), and reads world yaw and pitch from the rotated ray. The camera sits in the head
    and is assumed aligned with it; small parallax for very close objects is corrected by the
    confirmation snapshot.
    """
    from reachy_mini.utils.rotation import Rotation

    fx, fy, cx, cy = camera_intrinsics(width, height)
    ray = np.array([1.0, -(u - cx) / fx, -(v - cy) / fy], dtype=np.float64)
    rot = Rotation.from_euler("xyz", [pose.roll, pose.pitch, pose.head_yaw], degrees=True).as_matrix()
    w = np.asarray(rot, dtype=np.float64) @ ray
    yaw = math.degrees(math.atan2(w[1], w[0]))
    pitch = math.degrees(math.atan2(-w[2], math.hypot(w[0], w[1])))
    # keep yaw continuous with the current head yaw (e.g. near +-180)
    yaw = pose.head_yaw + wrap_deg(yaw - pose.head_yaw)
    return yaw, pitch


async def stable_snapshot(deps: Any, tries: int = 3) -> tuple[bytes | None, Pose]:
    """Snapshot plus the pose the head had while the frame was taken.

    Reads the pose before and after the frame; if the head moved more than 1 degree meanwhile (e.g.
    face tracking still settling), waits briefly and retries, then uses the pose read right after.
    """
    before = read_pose(deps.reachy_mini)
    jpeg = None
    for _ in range(max(1, tries)):
        before = read_pose(deps.reachy_mini)
        jpeg = await asyncio.to_thread(snapshot_jpeg, deps)
        after = read_pose(deps.reachy_mini)
        if jpeg is None:
            return None, after
        if max(abs(wrap_deg(after.head_yaw - before.head_yaw)), abs(after.pitch - before.pitch),
               abs(after.roll - before.roll), abs(after.body_yaw - before.body_yaw)) <= 1.0:
            return jpeg, after
        await msleep(0.3)
    return jpeg, read_pose(deps.reachy_mini)


def snapshot_jpeg(deps: Any) -> bytes | None:
    if not getattr(deps, "camera_enabled", True):
        return None
    media = getattr(deps.reachy_mini, "media", None)
    if media is None:
        return None
    try:
        token = INTERNAL_CAPTURE.set(True)  # look_at/scan snapshots: never wait on their own motion
        try:
            return media.get_frame_jpeg()
        finally:
            INTERNAL_CAPTURE.reset(token)
    except Exception as exc:  # noqa: BLE001
        logger.warning("snapshot failed: %s", exc)
        return None


# --------------------------------------------------------------------------- Gemini vision (REST)
DEFAULT_ENV_FILE = "~/.config/reachy_brains/env"
VISION_LOG_DEFAULT = "~/reachy_brains/vision_tools.jsonl"


def _env_file_values() -> dict[str, str]:
    path = Path(os.path.expanduser(os.environ.get("REACHY_BRAINS_ENV_FILE") or DEFAULT_ENV_FILE))
    out: dict[str, str] = {}
    try:
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def setting(name: str, default: str | None = None) -> str | None:
    v = os.environ.get(name)
    if v and v.strip():
        return v.strip()
    v = _env_file_values().get(name)
    return v.strip() if v and v.strip() else default


_GST: Any = None  # None = not tried, False = unavailable, else Gst module


def shrink_jpeg_gst(data: bytes, max_side: int, size: tuple[int, int]) -> bytes | None:
    """Downscale a JPEG with GStreamer (jpegdec/videoscale/jpegenc), which the robot ships for its camera.

    Used when Pillow is not installed (the robot default). Returns None on any failure so the caller
    can send the original image. Added by the vision/look update.
    """
    global _GST
    if _GST is None:
        try:
            import gi

            gi.require_version("Gst", "1.0")
            from gi.repository import Gst

            Gst.init(None)
            _GST = Gst
        except Exception:  # noqa: BLE001
            _GST = False
    if _GST is False:
        return None
    Gst = _GST
    w, h = size
    scale = max_side / max(w, h)
    ow = max(2, int(round(w * scale)) // 2 * 2)
    oh = max(2, int(round(h * scale)) // 2 * 2)
    pipe = None
    try:
        pipe = Gst.parse_launch(
            "appsrc name=src caps=image/jpeg ! jpegdec ! videoconvert ! videoscale ! "
            f"video/x-raw,width={ow},height={oh} ! jpegenc quality=85 ! appsink name=sink sync=false")
        src = pipe.get_by_name("src")
        sink = pipe.get_by_name("sink")
        bus = pipe.get_bus()
        pipe.set_state(Gst.State.PLAYING)
        src.emit("push-buffer", Gst.Buffer.new_wrapped(bytes(data)))
        src.emit("end-of-stream")
        sample = None
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:  # poll so a pipeline error fails fast instead of waiting
            sample = sink.emit("try-pull-sample", 50 * Gst.MSECOND)
            if sample is not None:
                break
            msg = bus.timed_pop_filtered(0, Gst.MessageType.ERROR)
            if msg is not None:
                return None
        if sample is None:
            return None
        buf = sample.get_buffer()
        out = bytes(buf.extract_dup(0, buf.get_size()))
        return out if out[:2] == b"\xff\xd8" else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("gstreamer downscale failed: %s", exc)
        return None
    finally:
        if pipe is not None:
            try:
                pipe.set_state(Gst.State.NULL)
            except Exception:  # noqa: BLE001
                pass


def shrink_jpeg(data: bytes, max_side: int) -> bytes:
    """Downscale: Pillow if present, else GStreamer (on the robot), else unchanged.

    Changed by the vision/look update: GStreamer fallback so the robot (no Pillow) also sends smaller stills.
    """
    size = jpeg_size(data)
    if max_side <= 0 or size is None or max(size) <= max_side:
        return data
    try:
        import io

        from PIL import Image
    except ImportError:
        return shrink_jpeg_gst(data, max_side, size) or data
    try:
        im = Image.open(io.BytesIO(data)).convert("RGB")
        im.thumbnail((max_side, max_side))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=85)
        return buf.getvalue()
    except Exception:  # noqa: BLE001
        return data


async def gemini_vision_json(prompt: str, images: list[bytes], schema: dict[str, Any], timeout_s: float = 20.0) -> dict[str, Any]:
    """Ask a Gemini vision model for JSON. {ok, data, usage, latency_s} or {ok: False, error}.

    Tries REACHY_VISION_MODEL first (default gemini-robotics-er-2-preview, a spatial model), then the
    fallbacks in REACHY_VISION_FALLBACK_MODELS (default gemini-3.1-flash-lite) on 429/5xx/timeouts.
    """
    import httpx

    key = setting("GEMINI_API_KEY")
    if not key:
        return {"ok": False, "error": "GEMINI_API_KEY is not set"}
    primary = setting("REACHY_VISION_MODEL", "gemini-robotics-er-2-preview") or "gemini-robotics-er-2-preview"
    fallbacks = [m.strip() for m in (setting("REACHY_VISION_FALLBACK_MODELS", "gemini-3.1-flash-lite") or "").split(",")]
    models = [primary] + [m for m in fallbacks if m and m != primary]
    max_side = int(setting("REACHY_VISION_MAX_SIDE", "768") or 768)
    parts: list[dict[str, Any]] = [{"text": prompt}]
    sent = 0
    for img in images:
        small = await asyncio.to_thread(shrink_jpeg, img, max_side)  # off the event loop
        sent += len(small)
        parts.append({"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(small).decode("ascii")}})
    body = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"responseMimeType": "application/json", "responseJsonSchema": schema, "temperature": 0.0},
    }
    t0 = time.monotonic()
    errors: list[str] = []
    result: dict[str, Any] = {"ok": False, "error": "no vision model tried"}
    async with httpx.AsyncClient(timeout=timeout_s) as client:
        for model in models:
            left = timeout_s - (time.monotonic() - t0)
            if left < 2.0:
                errors.append("time budget exhausted")
                break
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            try:
                r = await client.post(url, json=body, headers={"x-goog-api-key": key}, timeout=max(2.0, min(left, timeout_s / 2)))
                if r.status_code != 200:
                    errors.append(f"{model} HTTP {r.status_code}")
                    if r.status_code in (400, 403, 404, 408, 429, 500, 502, 503, 504):
                        continue  # includes an unavailable/retired model name: try the fallback
                    break
                try:
                    data = r.json()
                    text = "".join(p.get("text", "") for p in data["candidates"][0]["content"].get("parts", []))
                    json.loads(text)
                except (ValueError, KeyError, IndexError, TypeError) as exc:
                    errors.append(f"{model} unusable reply ({type(exc).__name__})")
                    continue
                result = {"ok": True, "data": json.loads(text), "usage": data.get("usageMetadata", {}),
                          "latency_s": round(time.monotonic() - t0, 2), "model": model,
                          "image_bytes": sent, "images": len(images)}
                if errors:
                    result["earlier_errors"] = errors
                break
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                errors.append(f"{model} {type(exc).__name__}")
                continue
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{model} {type(exc).__name__}: {exc}")
                break
    if not result.get("ok"):
        result = {"ok": False, "error": "; ".join(errors) or result.get("error"), "latency_s": round(time.monotonic() - t0, 2)}
    log_vision(result)
    return result


def log_vision(result: dict[str, Any]) -> None:
    try:
        path = Path(os.path.expanduser(setting("REACHY_VISION_LOG", VISION_LOG_DEFAULT) or VISION_LOG_DEFAULT))
        rec = {k: v for k, v in result.items() if k != "data"}
        rec["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        with path.open("a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# v2: persistent pose, shared motion state, closed-loop correction, camera gate,
# pitch-aware speech gestures. Added after the 4:40 PM CT desk test.
# ---------------------------------------------------------------------------

class MotionState:
    """Shared across all external tools (one common module per process).

    busy counts tool motions that are queued or running (look, gesture, look_at, scan, including
    their planning snapshots). generation changes every time a tool starts a motion. The camera
    gate waits while busy > 0, while a tool move is still travelling, and for SETTLE_S after the
    last change, so a camera call that starts in the same batch as a look still waits for it.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.busy = 0
        self.generation = 0
        self.last_change = time.monotonic()
        self.move: Any = None
        self.travel_end: float = 0.0   # monotonic time the current tool motion finishes travelling
        self.gate_installed = False
        self.gesture_guard = False
        self.target: Pose | None = None   # the pose the robot was asked to reach (for closed loop)
        self.command: Pose | None = None  # the pose actually commanded to reach it
        self.bias: dict[str, float] = {"pitch": 0.0, "roll": 0.0, "yaw_rel": 0.0, "body": 0.0}
        self.bias_at: Pose | None = None
        self.epoch = 0
        self.waiting = 0  # motion tools holding still while a vision call runs
        self.corrections: list = []

    def new_epoch(self) -> int:
        with self.lock:
            self.epoch += 1
            self.last_change = time.monotonic()
            return self.epoch

    def begin(self) -> None:
        with self.lock:
            self.busy += 1
            self.generation += 1
            self.last_change = time.monotonic()

    def end(self) -> None:
        with self.lock:
            self.busy = max(0, self.busy - 1)
            self.last_change = time.monotonic()

    def note_move(self, move: Any, travel_s: float) -> None:
        with self.lock:
            self.move = move
            self.travel_end = time.monotonic() + travel_s
            self.last_change = time.monotonic()


MOTION = MotionState()
SETTLE_S = 0.6
CAMERA_WAIT_MAX_S = 15.0  # then refuse with "still moving" (v3), never shoot mid-move
CAMERA_GRACE_S = 0.25  # let a look from the same tool batch register before the first frame


def is_current() -> bool:
    """True if this task's motion request is still the latest (or the task is not a motion tool)."""
    mine = MY_EPOCH.get()
    return mine < 0 or mine == MOTION.epoch


def checkpoint() -> None:
    if not is_current():
        raise Preempted("replaced by a newer motion request")


async def msleep(seconds: float) -> None:
    """Sleep that ends early with Preempted when a newer motion request (or stop) arrives."""
    end = time.monotonic() + max(0.0, seconds)
    while True:
        checkpoint()
        left = end - time.monotonic()
        if left <= 0:
            return
        await asyncio.sleep(min(0.05, left))


async def preemptible(aw: Any) -> Any:
    """Await something slow (a vision call) but give up as soon as a newer motion request arrives."""
    task = asyncio.ensure_future(aw)
    try:
        with MOTION.lock:
            MOTION.waiting += 1  # holding still while thinking: the camera may shoot meanwhile
        try:
            while not task.done():
                checkpoint()
                await asyncio.wait({task}, timeout=0.05)
        finally:
            with MOTION.lock:
                MOTION.waiting -= 1
        checkpoint()  # a result that lands just after a stop is stale
        return task.result()
    finally:
        if not task.done():
            task.cancel()


def travelling(now: float | None = None) -> bool:
    now = time.monotonic() if now is None else now
    mv = MOTION.move
    if mv is None or now >= MOTION.travel_end:
        return False
    if getattr(mv, "released_early", False) or getattr(mv, "finished", False):
        return False
    return True


def motion_settled() -> bool:
    with MOTION.lock:
        if MOTION.busy - MOTION.waiting > 0 or travelling():
            return False
        return time.monotonic() - MOTION.last_change >= SETTLE_S


async def wait_until_settled(timeout_s: float | None = None, grace_s: float = CAMERA_GRACE_S) -> float:
    """Wait until no tool motion is in flight or just finished. Returns seconds waited."""
    timeout_s = CAMERA_WAIT_MAX_S if timeout_s is None else timeout_s
    t0 = time.monotonic()
    if grace_s > 0:
        await asyncio.sleep(grace_s)
    while not motion_settled():
        if time.monotonic() - t0 >= timeout_s:
            break
        await asyncio.sleep(0.05)
    return time.monotonic() - t0


def install_camera_gate(robot: Any = None) -> bool:
    """Make the app's built-in camera tool wait for tool motion to settle before it captures.

    The built-in camera tool loads before external tools and cannot be replaced by a file, but its
    class can be wrapped. Camera.__call__ runs on the event loop and calls media.get_frame_jpeg()
    directly, so awaiting the settle there blocks nothing else. look_at/scan snapshots call media
    directly and are not delayed.
    """
    try:
        from reachy_mini_conversation_app.tools import camera as cam_mod
    except Exception:  # noqa: BLE001
        return False
    cls = getattr(cam_mod, "Camera", None)
    if cls is None or getattr(cls, "_reachy_brains_gated", False):
        return cls is not None
    orig = cls.__call__

    import functools

    @functools.wraps(orig)
    async def gated(self: Any, deps: Any, **kwargs: Any) -> Any:
        waited = await wait_until_settled()
        if not motion_settled():
            logger.info("camera refused after %.1f s: still moving", waited)
            log_motion({"event": "camera_refused_moving", "waited_s": round(waited, 2)})
            return {"error": "still moving, so no picture was taken. Try again once I have stopped."}
        if waited > CAMERA_GRACE_S + 0.05:
            logger.info("camera waited %.2f s for motion to settle", waited)
        return await orig(self, deps, **kwargs)

    cls.__call__ = gated
    cls._reachy_brains_gated = True
    MOTION.gate_installed = True
    return True


INTERNAL_CAPTURE: contextvars.ContextVar[bool] = contextvars.ContextVar("reachy_brains_internal_capture", default=False)


# ---------------------------------------------------------------------------
# v2 closed-loop pose correction
# ---------------------------------------------------------------------------
CL_TOL_DEG = 2.0
CL_MAX_ITERS = 3
CL_MAX_STEP = {"pitch": 10.0, "roll": 8.0, "yaw_rel": 12.0, "body": 6.0}
CL_BIAS_LIMIT = {"pitch": 12.0, "roll": 8.0, "yaw_rel": 15.0, "body": 6.0}
CL_SETTLE_S = 0.35
CL_BIAS_NEAR_PITCH = 12.0
CL_BIAS_NEAR_BODY = 30.0
CL_REJECT_ERR = 12.0


def _components(p: Pose) -> dict[str, float]:
    return {"pitch": p.pitch, "roll": p.roll, "yaw_rel": wrap_deg(p.head_yaw - p.body_yaw), "body": p.body_yaw}


def bias_for(target: Pose) -> dict[str, float]:
    """Learned compensation, used only near the pose where it was learned (sag depends on pose)."""
    at = MOTION.bias_at
    zero = {"pitch": 0.0, "roll": 0.0, "yaw_rel": 0.0, "body": 0.0}
    if at is None:
        return zero
    if abs(target.pitch - at.pitch) > CL_BIAS_NEAR_PITCH or abs(wrap_deg(target.body_yaw - at.body_yaw)) > CL_BIAS_NEAR_BODY:
        return zero
    return dict(MOTION.bias)


def _apply_bias(target: Pose, bias: dict[str, float]) -> Pose:
    c = Pose(
        head_yaw=0.0,
        pitch=clamp(target.pitch - bias["pitch"], -PITCH_UP_MAX, PITCH_DOWN_MAX),
        roll=clamp(target.roll - bias["roll"], -MAX_ROLL, MAX_ROLL),
        body_yaw=clamp(target.body_yaw - bias["body"], -MAX_BODY_YAW, MAX_BODY_YAW),
        antennas=tuple(target.antennas), x=target.x, y=target.y, z=target.z,
    )
    lim = max_rel_for_pitch(c.pitch)
    rel = clamp(wrap_deg(target.head_yaw - target.body_yaw) - bias["yaw_rel"], -lim, lim)
    c.head_yaw = c.body_yaw + rel
    if c.pitch > WOBBLE_SAFE_PITCH:
        c.x, c.y = 0.0, 0.0
    return c


def unbias(cmd: Pose) -> Pose:
    """The requested pose a compensated command stands for (inverse of _apply_bias).

    A pose read back from the commanded setpoint already contains the sag compensation; planning
    from it as if it were a request would apply the compensation twice (review 6, item 1).
    """
    b = bias_for(cmd)
    t = cmd.copy()
    t.pitch = clamp(cmd.pitch + b["pitch"], -PITCH_UP_MAX, PITCH_DOWN_MAX)
    t.roll = clamp(cmd.roll + b["roll"], -MAX_ROLL, MAX_ROLL)
    t.body_yaw = clamp(cmd.body_yaw + b["body"], -MAX_BODY_YAW, MAX_BODY_YAW)
    t.head_yaw = t.body_yaw + wrap_deg(cmd.head_yaw - cmd.body_yaw) + b["yaw_rel"]
    return t


def _within_tol(target: Pose, reached: Pose) -> tuple[bool, dict[str, float]]:
    t, r = _components(target), _components(reached)
    err = {k: wrap_deg(r[k] - t[k]) if k in ("yaw_rel", "body") else r[k] - t[k] for k in t}
    return max(abs(v) for v in err.values()) <= CL_TOL_DEG, err


CL_SAMPLE_S = 1.7     # one full yaw-wobble period (0.6 Hz) so the median rejects speech wobble
CL_SAMPLE_DT = 0.05
CL_QUIET_SAMPLE_S = 0.5  # steady head: a short median is enough (stretched to CL_SAMPLE_S on wobble)


CL_STEADY_SPREAD_DEG = 2.5  # quiet samples vary less than this; more means speech wobble is on


def _spread(samples: list["Pose"]) -> float:
    ys = [wrap_deg(x.head_yaw - samples[0].head_yaw) for x in samples]
    ps = [x.pitch for x in samples]
    return max(max(ys) - min(ys), max(ps) - min(ps))


async def measured_median(deps: Any, window_s: float | None = None) -> Pose:
    """Median measured pose, rejecting the audio-reactive head wobble.

    Default window: 0.5 s when the head is steady, stretched to a full wobble period (1.7 s) as soon
    as the samples spread more than CL_STEADY_SPREAD_DEG (speech wobble on). This cut a look's
    correction time from 5-10 s to about 1-2 s when Reachy is quiet (v3).
    """
    adaptive = window_s is None
    if window_s is None:
        window_s = CL_QUIET_SAMPLE_S
    samples: list[Pose] = []
    t0 = time.monotonic()
    t_end = t0 + window_s
    while True:
        samples.append(read_pose(deps.reachy_mini))
        now = time.monotonic()
        if now >= t_end:
            if adaptive and t_end < t0 + CL_SAMPLE_S and _spread(samples) > CL_STEADY_SPREAD_DEG:
                t_end = t0 + CL_SAMPLE_S
            else:
                break
        await msleep(CL_SAMPLE_DT)
    def med(vals: list[float]) -> float:
        return float(np.median(vals))
    ref = samples[-1]
    return Pose(
        head_yaw=ref.head_yaw + med([wrap_deg(x.head_yaw - ref.head_yaw) for x in samples]),
        pitch=med([x.pitch for x in samples]),
        roll=med([x.roll for x in samples]),
        body_yaw=ref.body_yaw + med([wrap_deg(x.body_yaw - ref.body_yaw) for x in samples]),
        antennas=ref.antennas, x=ref.x, y=ref.y, z=ref.z,
    )


async def closed_loop_correct(deps: Any, target: Pose, hold_s: float) -> list[dict[str, float]]:
    """Nudge the commanded pose until the MEASURED pose matches the requested target.

    Each iteration takes the median pose over one speech-wobble period (so talking does not get
    learned as a bias), adds the remaining error to the bias, and re-commands target - bias behind
    the current hold. Stops within CL_TOL_DEG or after CL_MAX_ITERS.
    """
    history: list[dict[str, float]] = []
    MOTION.target = target.copy()
    cmd = MOTION.command.copy() if MOTION.command is not None else target.copy()
    bias = bias_for(target)
    passes = 0
    t_start = time.monotonic()
    for _ in range(CL_MAX_ITERS):
        await msleep(CL_SETTLE_S)
        if not HOLD.active():
            break
        try:
            reached = await measured_median(deps)
        except Preempted:
            raise
        except Exception:  # noqa: BLE001
            break
        if not HOLD.active():
            break
        ok, err = _within_tol(target, reached)
        history.append({k: round(v, 1) for k, v in err.items()})
        if ok:
            break
        if max(abs(v) for v in err.values()) > CL_REJECT_ERR:
            break  # unreachable or disturbed, not sag: do not learn from it
        for k in bias:
            step = clamp(err[k], -CL_MAX_STEP[k], CL_MAX_STEP[k])
            bias[k] = clamp(bias[k] + step, -CL_BIAS_LIMIT[k], CL_BIAS_LIMIT[k])
        new_cmd = _apply_bias(target, bias)
        if travel_deg(cmd, new_cmd) < 0.3:
            break
        start = commanded_pose(deps)
        move = make_move(limit_speed([(0.0, start), (0.6, new_cmd)]), hold_s=hold_s,
                         return_to_rest=not math.isinf(hold_s), manager=deps.movement_manager)
        command_move(deps, move, append=True)
        passes += 1
        MOTION.note_move(move, move.motion_end)
        set_hold(deps.movement_manager, new_cmd, move.hold_end, move)
        MOTION.command = new_cmd.copy()
        cmd = new_cmd
        await msleep(move.motion_end + 0.1)
        MOTION.bias = dict(bias)
    MOTION.command = cmd.copy()
    MOTION.bias = dict(bias)
    MOTION.bias_at = target.copy()
    MOTION.corrections = history
    try:
        final = history[-1] if history else {}
        log_motion({"event": "closed_loop", "asked": compact_pose(target), "passes": passes,
                    "measurements": len(history), "final_err": final,
                    "final_max_err": round(max((abs(v) for v in final.values()), default=0.0), 1),
                    "within_tol": bool(final) and max(abs(v) for v in final.values()) <= CL_TOL_DEG,
                    "bias": {k: round(v, 1) for k, v in bias.items()},
                    "seconds": round(time.monotonic() - t_start, 1)})
    except Exception:  # noqa: BLE001
        pass
    return history


def held_command() -> Pose | None:
    """The compensated pose currently held (for gestures that must keep the correction)."""
    if HOLD.active() and MOTION.command is not None and MOTION.target is not None:
        return MOTION.command.copy()
    return None


# ---------------------------------------------------------------------------
# v2 speech-gesture guard (item 5)
# ---------------------------------------------------------------------------
GESTURE_FULL_BELOW_PITCH = 15.0   # talking gestures play fully up to this held pitch (down)
GESTURE_MIN_SCALE = 0.25


def held_pitch_now(mm: Any) -> float | None:
    """Pitch of the pose our persistent hold is keeping, or None if we are not holding one."""
    if HOLD.held is None or not HOLD.active():
        return None
    return float(HOLD.held.pitch)


def gesture_scale_for_pitch(pitch: float) -> float:
    """1.0 up to 15 deg down, falling linearly to GESTURE_MIN_SCALE at the 35 deg down limit."""
    if pitch <= GESTURE_FULL_BELOW_PITCH:
        return 1.0
    frac = clamp((pitch - GESTURE_FULL_BELOW_PITCH) / (PITCH_DOWN_MAX - GESTURE_FULL_BELOW_PITCH), 0.0, 1.0)
    return 1.0 - frac * (1.0 - GESTURE_MIN_SCALE)


def _scaled_rotation(Rm: Any, scale: float) -> Any:
    """Rotation matrix raised to a fractional power (axis-angle scaling), numpy only."""
    Rm = np.asarray(Rm, dtype=np.float64)
    c = clamp((float(np.trace(Rm)) - 1.0) / 2.0, -1.0, 1.0)
    ang = math.acos(c)
    if ang < 1e-9:
        return np.eye(3)
    if abs(math.pi - ang) < 1e-6:
        w, v = np.linalg.eigh(Rm)
        axis = np.real(v[:, int(np.argmax(w))])
    else:
        axis = np.array([Rm[2, 1] - Rm[1, 2], Rm[0, 2] - Rm[2, 0], Rm[1, 0] - Rm[0, 1]]) / (2.0 * math.sin(ang))
    a = ang * scale
    K = np.array([[0, -axis[2], axis[1]], [axis[2], 0, -axis[0]], [-axis[1], axis[0], 0]])
    return np.eye(3) + math.sin(a) * K + (1.0 - math.cos(a)) * (K @ K)


def install_gesture_guard(mm: Any) -> bool:
    """Skip the app's recorded talking gestures while a look pose is held.

    Recorded gestures (e.g. yes1) are absolute poses around rest. Played while the head is pitched
    down toward the desk they pull it back toward rest, and with the speech wobble on top the
    daemon hit 'Collision detected or head pose not achievable' five times at 4:44:07-09. While a
    look pose is held, the held pose wins; gestures play normally again at rest.
    """
    if mm is None or getattr(mm, "_reachy_brains_gesture_guard", False):
        return False
    orig = getattr(mm, "play_gesture", None)
    if orig is None:
        return False

    def guarded(move: Any) -> None:
        try:
            if HOLD.held is not None and HOLD.active() and not is_rest(HOLD.held):
                logger.info("speech gesture skipped while holding a look pose")
                return None
        except Exception:  # noqa: BLE001
            pass
        return orig(move)

    mm.play_gesture = guarded
    mm._reachy_brains_gesture_guard = True
    MOTION.gesture_guard = True
    return True


def compact_pose(p: Pose) -> dict[str, float]:
    """Short pose for tool results (fewer tokens re-billed every turn). Angles in the owner's frame."""
    return {
        "head_yaw": round(p.head_yaw, 1),
        "head_rel_body": round(wrap_deg(p.head_yaw - p.body_yaw), 1),
        "pitch": round(p.pitch, 1),
        "roll": round(p.roll, 1),
        "body_yaw": round(p.body_yaw, 1),
    }


def shift_like(p: Pose, base: Pose, cmd_base: Pose) -> Pose:
    """Map a gesture keyframe planned around the requested base onto the compensated held pose."""
    q = p.copy()
    q.pitch = clamp(p.pitch + (cmd_base.pitch - base.pitch), -PITCH_UP_MAX, PITCH_DOWN_MAX)
    q.roll = clamp(p.roll + (cmd_base.roll - base.roll), -MAX_ROLL, MAX_ROLL)
    q.body_yaw = clamp(p.body_yaw + (cmd_base.body_yaw - base.body_yaw), -MAX_BODY_YAW, MAX_BODY_YAW)
    rel = wrap_deg(p.head_yaw - p.body_yaw) + wrap_deg((cmd_base.head_yaw - cmd_base.body_yaw) - (base.head_yaw - base.body_yaw))
    q.head_yaw = q.body_yaw + clamp(rel, -MAX_REL_YAW, MAX_REL_YAW)
    return q


# Install the camera gate when the tools load (app startup), not on the first motion-tool call,
# so a camera call that comes before any look is gated too.
try:
    install_camera_gate()
except Exception:  # noqa: BLE001
    pass


def log_motion(entry: dict[str, Any]) -> None:
    """Append one compact line to the motion log (correction passes, refusals, stops)."""
    try:
        path = Path(os.path.expanduser(setting("REACHY_MOTION_LOG", "~/reachy_brains/motion.jsonl") or ""))
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **entry}
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, separators=(",", ":")) + "\n")
    except Exception:  # noqa: BLE001
        pass


def freeze(deps: Any) -> Pose:
    """Stop all motion now and hold exactly where the head and body are commanded this instant.

    Bumps the motion epoch (so every running or waiting motion tool cancels itself before it can
    queue anything), clears the app's move queue, and holds the live setpoint persistently.
    """
    epoch = MOTION.new_epoch()
    MY_EPOCH.set(epoch)
    mm = deps.movement_manager
    # with face tracking on, the daemon is steering the head: freeze where it really is
    tracking_was_on = tracking_enabled(mm)
    here = read_pose(deps.reachy_mini) if tracking_was_on else commanded_pose(deps)
    pause_tracking(mm)
    here.x = clamp(here.x, -TRANSLATION_LIMITS_MM["x"], TRANSLATION_LIMITS_MM["x"])
    here.y = clamp(here.y, -TRANSLATION_LIMITS_MM["y"], TRANSLATION_LIMITS_MM["y"])
    here.z = clamp(here.z, -TRANSLATION_LIMITS_MM["z_down"], TRANSLATION_LIMITS_MM["z_up"])
    move = make_move([(0.0, here)], hold_s=math.inf, return_to_rest=False, manager=mm)
    command_move(deps, move)
    MOTION.note_move(move, 0.0)
    set_hold(mm, here, math.inf, move)
    MOTION.command = here.copy()
    MOTION.target = here.copy() if tracking_was_on else unbias(here)
    log_motion({"event": "stop", "held": compact_pose(here)})
    return here


def start_pose(deps: Any, measured: bool = False) -> Pose:
    """Pose to plan a new move from (v3 latest-wins).

    - A previous move cut off while still travelling: the live commanded setpoint (where the robot
      is right now, without the speech wobble a raw head reading would carry).
    - measured=True (relative requests): the requested (held) pose, but with the body yaw taken from
      the body joint when it really sits elsewhere (stopped short at its limit, or stopped mid-turn);
      the head keeps its angle on the body.
    - Otherwise the requested (held) pose.
    """
    if travelling():
        p = unbias(commanded_pose(deps))
    else:
        p = planning_pose(deps)
        if measured:
            try:
                body = read_pose(deps.reachy_mini).body_yaw
                if abs(body - p.body_yaw) > BODY_STALL_DEG:
                    rel = p.head_yaw - p.body_yaw
                    p.body_yaw = body
                    p.head_yaw = body + rel
            except Exception:  # noqa: BLE001
                pass
    p.x = clamp(p.x, -TRANSLATION_LIMITS_MM["x"], TRANSLATION_LIMITS_MM["x"])
    p.y = clamp(p.y, -TRANSLATION_LIMITS_MM["y"], TRANSLATION_LIMITS_MM["y"])
    p.z = clamp(p.z, -TRANSLATION_LIMITS_MM["z_down"], TRANSLATION_LIMITS_MM["z_up"])
    p.body_yaw = clamp(p.body_yaw, -MAX_BODY_YAW, MAX_BODY_YAW)
    return p


BODY_STALL_DEG = 4.0  # body sag/backlash is about 3 deg; beyond this the body really is elsewhere


def face_target_args(yaw: float, pitch: float) -> dict[str, Any]:
    """look args that turn the body to face a target squarely (head straight on the body)."""
    body = clamp(yaw, -MAX_BODY_YAW, MAX_BODY_YAW)
    return {"yaw_deg": yaw, "pitch_deg": pitch, "body_yaw_deg": body}


def body_relative_phrase(world_yaw: float, body_yaw: float) -> str:
    """'45 deg to my left' relative to where my body faces now (Reachy's own frame)."""
    rel = wrap_deg(world_yaw - body_yaw)
    if abs(rel) < 8.0:
        return "straight ahead of my body"
    side = "left" if rel > 0 else "right"
    if abs(rel) > 150.0:
        return f"behind me ({abs(rel):.0f} deg to my {side})"
    return f"{abs(rel):.0f} deg to my {side}"


def in_envelope(p: Pose) -> Pose:
    """Clamp a pose (e.g. a gesture keyframe) into the steep-pitch wobble margin."""
    q = p.copy()
    lim = max_rel_for_pitch(q.pitch)
    rel = wrap_deg(q.head_yaw - q.body_yaw)
    if abs(rel) > lim:
        q.head_yaw = q.body_yaw + math.copysign(lim, rel)
    if q.pitch > WOBBLE_SAFE_PITCH:
        q.x, q.y = 0.0, 0.0
    return q

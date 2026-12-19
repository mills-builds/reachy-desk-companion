"""Pose definitions for the Option A 3-angle cradle. Head pieces unchanged."""
import sys, os, math
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from heads import make_head
import stands, options_build as ob

W, H, R = 194.0, 136.0, 20.0
ANGLES = (12.0, 20.0, 28.0)
# Y shift of each pose relative to the front-bottom-aligned placement (FB corner at y=-31.75)
SHIFT = {12.0: 0.0, 20.0: 15.0, 28.0: 29.0}
LIFT = 1.6          # head bottom sits on a recessed floor at z=LIFT
FB_Y = -31.75

def head_parts():
    return make_head(W, H, R, white_depth=7.0, body_depth=16.0, accent=False, door=True)

def pose_tf(p, t, shift=None, lift=None):
    ref = ob.head_ref(p)
    tf = list(stands.head_transform(ref, t))
    fb = stands.to_asm(-H / 2, 0.0, tf)[0]
    tf[1] += FB_Y - fb
    tf[1] += SHIFT[t] if shift is None else shift
    tf[2] += LIFT if lift is None else lift
    return tuple(tf)

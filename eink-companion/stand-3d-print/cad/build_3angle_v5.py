#!/usr/bin/env python
"""Option A 3-angle cradle v5: strengthens both cheeks and eliminates mid-air overhangs.
Changes from v4.1 (build_3angle_v4.py):
  1. Full-depth rear cheek buttresses on BOTH sides (|x| = 63..101 mm) carried solidly down
     into the base (z = 0..104 mm) behind the 12 deg pose plane, clipped to the base's
     concentric inset footprint (2 mm inset, R=22 mm) so there is zero overhang off the base
     and zero floating inner cheek above the 12 deg cut.
  2. Self-supporting USB-C opening on the left outer side wall (x = -101..-97.5 mm):
     - Keeps the full y <= 56.5 mm, z = 24..48 mm clear opening for all 3 poses (12/20/28 deg).
     - Replaces the flat 13.4 mm horizontal overhang at z = 48 with a 45 deg upward-forward
       chamfer (y = 56.5 at z = 48 -> y = 44.5 at z = 60), eliminating unsupported bridging.
     - Rounds the lower-rear inside corner at (y = 56.5, z = 24) with an R3 fillet to
       eliminate the sharp 90 deg stress riser across layer lines.
  3. Base footprint, front lip, raised deck, and all three angle grooves (12/20/28 deg)
     are unchanged so already-printed head parts (faceplate, rear body, rear door) fit identically.

Run: python3 build_3angle_v5.py
"""
import sys, os, math
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT); sys.path.insert(0, HERE)
import cadquery as cq
from cadquery import exporters
import stands
from cad_common import box
from build_options import panel_solid, board_solid
import poses
from poses import *
from options_build import rr_xy, try_fillet, heads_envelope

OUT = HERE
ALIGN = {12.0: 61.96, 20.0: 29.85, 28.0: 0.0}

def tf_of(p, t):
    tf = list(poses.pose_tf(p, t))
    tf[1] += ALIGN[t]
    return tuple(tf)

# Base, lip, deck, grooves: identical to v4.1
BASE_W, BASE_R, BASE_T = 206.0, 24.0, 6.0
BASE_FRONT, BASE_REAR = -41.15, 88.0
LIP_BACK = -32.15
DECK_TOP = 6.0
DECK_FRONT = LIP_BACK - 0.3
DECK_REAR = 62.0
GROOVE_CLEAR = 0.4
TOWER_X = (63.0, 101.0)
CLEAR = 0.5

# v5 rear buttress inset from base perimeter (keeps buttress cleanly inside the 1.6 mm base top fillet)
BUTTRESS_INSET = 2.0
BUTTRESS_REAR_MAX = BASE_REAR - 3.0  # 85.0 mm, matching v4.1 cheek rear clip

# v5 USB-C opening parameters (left outer side wall x = -101..-97.5)
USB_NOTCH_Y_BACK = 56.5
USB_NOTCH_Z0 = 24.0
USB_NOTCH_Z1 = 48.0
USB_NOTCH_CHAMFER = 12.0   # 45 deg upward-forward slope from (y=56.5, z=48) to (y=44.5, z=60)
USB_NOTCH_FILLET_R = 3.0   # smooth radius at lower-rear corner (y=56.5, z=24)

def rear_plane(p, t):
    tf = tf_of(p, t)
    zbb = p["info"]["z_bb"]
    py, pz = stands.to_asm(0.0, zbb, tf)
    a = math.radians(t)
    return (py, pz), (math.cos(a), -math.sin(a)), (math.sin(a), math.cos(a))

def rear_y_at_z(p, t, z, off=0.0):
    (py, pz), n, u = rear_plane(p, t)
    s = (z - pz - off * n[1]) / u[1]
    return py + off * n[0] + s * u[0]

def slab_behind(p, t, z0, z1, off0, off1, x0, x1):
    pts = [(rear_y_at_z(p, t, z0, off0), z0), (rear_y_at_z(p, t, z1, off0), z1),
           (rear_y_at_z(p, t, z1, off1), z1), (rear_y_at_z(p, t, z0, off1), z0)]
    return stands.prism_x(pts, x0, x1)

def usb_notch_cutter():
    """Self-supporting USB-C pass-through cutter for the left outer side wall (x = -104..-96.9).
    Profile in YZ:
      - Open to front (y = -60)
      - Bottom horizontal at z = 24.0, curving up with R3 fillet into vertical back wall y = 56.5
      - Vertical back wall y = 56.5 from z = 24+R to z = 48.0
      - 45 deg upward-forward ceiling from (y = 56.5, z = 48.0) to (y = 44.5, z = 60.0),
        then horizontal forward to y = -60 at z = 60.0 (past the 28 deg front edge of the cheek).
    """
    r = USB_NOTCH_FILLET_R
    yb = USB_NOTCH_Y_BACK
    z0 = USB_NOTCH_Z0
    z1 = USB_NOTCH_Z1
    ch = USB_NOTCH_CHAMFER
    # Build smooth arc points for the R3 inside corner at (yb, z0)
    # Center of fillet circle is (yb - r, z0 + r)
    arc_pts = []
    n_seg = 12
    for i in range(n_seg + 1):
        ang = -math.pi / 2 + (math.pi / 2) * (i / n_seg)  # -90 deg (bottom) -> 0 deg (back wall)
        arc_pts.append((yb - r + r * math.cos(ang), z0 + r + r * math.sin(ang)))
    pts = [
        (-60.0, z0),
        *arc_pts,
        (yb, z1),
        (yb - ch, z1 + ch),
        (-60.0, z1 + ch),
    ]
    return stands.prism_x(pts, -104.0, -96.9)

def build():
    p = head_parts()
    zbb = p["info"]["z_bb"]
    base_d = BASE_REAR - BASE_FRONT
    base_cy = (BASE_FRONT + BASE_REAR) / 2

    stand = rr_xy(BASE_W, base_d, BASE_R, 0.0, BASE_T, cy=base_cy)
    stand = try_fillet(stand, ">Z", 1.6)
    lip = rr_xy(150.0, 9.0, 4.0, 0.0, 9.5, cy=LIP_BACK - 4.5)
    lip = try_fillet(lip, ">Z", 1.5)
    stand = stand.union(lip)
    deck = box(-99.0, 99.0, DECK_FRONT, DECK_REAR, 0.0, DECK_TOP)
    stand = stand.union(deck)

    # Cut the 3 angle grooves in the deck (identical to v4.1)
    env = heads_envelope(W, H, R, 0.0, zbb, grow=GROOVE_CLEAR)
    for t in ANGLES:
        stand = stand.cut(stands.place(env, tf_of(p, t)))

    # Concentric inset base planform for the full-depth rear buttresses
    inset_plan = rr_xy(
        BASE_W - 2 * BUTTRESS_INSET,
        base_d - 2 * BUTTRESS_INSET,
        BASE_R - BUTTRESS_INSET,
        -1.0, 104.0,
        cy=base_cy,
    )

    for sx in (-1, 1):
        x0, x1 = sorted((sx * TOWER_X[0], sx * TOWER_X[1]))
        # (A) Original v4.1 28-deg cheek profile (preserves outer side capture & upper silhouette)
        cheek_28 = slab_behind(p, 28.0, -1.0, 104.0, CLEAR, 26.0, x0, x1)
        cheek_28 = cheek_28.intersect(box(x0 - 1, x1 + 1, -60, BUTTRESS_REAR_MAX, -2, 120))

        # (B) v5 solid rear buttress: fills everything behind the 12-deg pose down to z=0,
        # clipped to the concentric inset base planform and y <= BUTTRESS_REAR_MAX.
        # Guarantees full solid contact with the base across |x| = 63..101 mm and zero floating overhangs.
        buttress = slab_behind(p, 12.0, -1.0, 104.0, CLEAR, 50.0, x0, x1)
        buttress = buttress.intersect(inset_plan)
        buttress = buttress.intersect(box(x0 - 1, x1 + 1, -60, BUTTRESS_REAR_MAX, -2, 104.0))

        # (C) Fill the small V-shaped gap on the outer side wall (|x| = 97.5..101, y = 49..56, z = 0..24)
        # between cheek_28 and the 12-deg buttress (per Claude adversarial review).
        # Completely outside the head (|x| <= 97.5) and below the USB-C notch (z >= 24).
        ox0, ox1 = sorted((sx * 97.5, sx * TOWER_X[1]))
        outer_bridge = box(ox0, ox1, 35.0, 64.0, -1.0, 24.5).intersect(inset_plan)
        stand = stand.union(cheek_28).union(buttress).union(outer_bridge)

    # Cheeks must clear every head pose by CLEAR (0.5 mm)
    env0 = heads_envelope(W, H, R, 0.0, zbb, grow=CLEAR)
    for t in ANGLES:
        stand = stand.cut(stands.place(env0, tf_of(p, t)))

    # v5 left-side USB-C opening: 45-deg self-supporting ceiling + R3 filleted lower corner
    stand = stand.cut(usb_notch_cutter())

    # Flat bottom at z = 0
    stand = stand.cut(box(-200, 200, -200, 200, -5, 0))
    stand = stand.clean()

    asm = {"stand": stand}
    for t in ANGLES:
        tf = tf_of(p, t); k = int(t)
        asm["white_%d" % k] = stands.place(p["white"], tf)
        asm["body_%d" % k] = stands.place(p["body"], tf)
        asm["door_%d" % k] = stands.place(p["door"], tf)
        asm["panel_%d" % k] = stands.place(panel_solid(), tf)
        asm["board_%d" % k] = stands.place(board_solid(), tf)
    return asm, p

if __name__ == "__main__":
    asm, p = build()
    st = asm["stand"]
    exporters.export(st, os.path.join(OUT, "asm_stand_v5.stl"))
    exporters.export(st, os.path.join(OUT, "print_black_stand_3angle_v5.stl"))
    bb = st.val().BoundingBox()
    print("v5 stand solids:", len(st.solids().vals()),
          "vol_cm3:", round(st.val().Volume() / 1000.0, 2),
          "bbox:", [round(v, 2) for v in (bb.xmin, bb.xmax, bb.ymin, bb.ymax, bb.zmin, bb.zmax)])

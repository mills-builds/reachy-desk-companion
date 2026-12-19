#!/usr/bin/env python
"""Build the three Reachy-inspired e-ink desk options.
  A  Companion Pod      - squircle white face on a black cradle with two rear support cheeks
  B  Pedestal Console   - white visor head on a black neck + rounded foot (Reachy head-on-neck)
  C  Studio Monolith    - low white front shell, black accent rim, integral black wedge, rear door
Run: /workspace/cqenv/bin/python options_build.py [A B C]

Exports per option into options/<X>/:
  asm_*.stl    assembly coordinates (desk Z=0, +Z up, front faces -Y)  -> renders
  print_*.stl  print orientation (flat on Z=0)                          -> slicing
"""
import math, os, sys, json
import cadquery as cq
from cadquery import exporters
from cad_common import *
import heads, stands
from heads import make_head
from build_options import panel_solid, board_solid

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "options")
TILT = 18.0


def head_ref(p):
    ref = p["white"].union(p["body"])
    if p.get("door") is not None:
        ref = ref.union(p["door"])
    return ref


def rr_xy(w, d, r, z0, z1, cx=0.0, cy=0.0):
    return (cq.Workplane("XY", origin=(cx, cy, z0)).sketch().rect(w, d).vertices().fillet(r)
            .finalize().extrude(z1 - z0))


def stadium_xy(length, width, z0, z1, cx=0.0, cy=0.0):
    """Rounded-end slot (capsule) along X."""
    return (cq.Workplane("XY", origin=(cx, cy, z0)).slot2D(length, width).extrude(z1 - z0))


def heads_envelope(W, H, R, z_front, z_back, grow=0.4):
    return rrect_prism(W + 2 * grow, H + 2 * grow, R + grow, (z_front + grow) - (z_back - grow),
                       z_back - grow)


def on_bed(obj):
    bb = obj.val().BoundingBox()
    return obj.translate((0, 0, -bb.zmin))


def rear_helpers(tf, z_bb, tilt):
    t = math.radians(tilt)
    n = (math.cos(t), -math.sin(t))       # outward rear normal (assembly y,z)
    def rear(yl, off=0.0):
        y, z = stands.to_asm(yl, z_bb, tf)
        return (y + off * n[0], z + off * n[1])
    return rear, n


def try_fillet(obj, sel, r):
    try:
        return obj.edges(sel).fillet(r)
    except Exception as e:
        print("fillet failed", sel, r, e)
        return obj


# ------------------------------------------------------------------ Option A : Companion Pod
def option_A():
    W, H, R, tilt = 194.0, 136.0, 20.0, TILT
    p = make_head(W, H, R, white_depth=7.0, body_depth=16.0, accent=False, door=True)
    ref = head_ref(p)
    tf = stands.head_transform(ref, tilt)
    z_bb = p["info"]["z_bb"]
    rear, n = rear_helpers(tf, z_bb, tilt)

    base_w, base_d, base_r, base_t = 206.0, 96.0, 24.0, 6.0
    stand = rr_xy(base_w, base_d, base_r, 0.0, base_t, cy=13.0)
    stand = try_fillet(stand, ">Z", 1.6)

    cheek_top_local = 22.0
    for sx in (-1, 1):
        x0, x1 = sorted((sx * 63.0, sx * 101.0))
        pbf = rear(-H / 2 - 1.0, 0.0)
        ptf = rear(cheek_top_local, 0.0)
        ptb = rear(cheek_top_local, 24.0)
        pmb = rear(-10.0, 34.0)          # bulging belly of the teardrop
        pbb = rear(-H / 2 - 1.0, 40.0)
        pts = [(pbf[0], -1.0), ptf, ptb, pmb, (pbb[0], -1.0)]
        cheek = stands.prism_x(pts, x0, x1)
        cheek = try_fillet(cheek, "|X", 4.0)
        stand = stand.union(cheek)

    # front retaining lip in front of the head's lower front edge
    yb_front = stands.to_asm(-H / 2, 0.0, tf)[0]
    lip_back = yb_front - 0.4
    lip = rr_xy(150.0, 9.0, 4.0, 0.0, 9.5, cy=lip_back - 4.5)
    lip = try_fillet(lip, ">Z", 1.5)
    stand = stand.union(lip)

    env = heads_envelope(W, H, R, 0.0, z_bb, grow=0.4)
    stand = stand.cut(stands.place(env, tf))
    stand = stand.cut(box(-200, 200, -200, 200, -5, 0))   # trim anything below the desk

    asm = {"white": stands.place(p["white"], tf), "body": stands.place(p["body"], tf),
           "door": stands.place(p["door"], tf), "stand": stand,
           "panel": stands.place(panel_solid(), tf), "board": stands.place(board_solid(), tf)}
    prints = {"white_faceplate": p["white"].rotate((0, 0, 0), (1, 0, 0), 180),
              "black_body": on_bed(p["body"]),  # rear skin down, cavity up
              "black_door": on_bed(p["door"]),  # plate down
              "black_stand": stand}
    return asm, prints, dict(W=W, H=H, R=R, tilt=tilt, head=p["info"])


# ------------------------------------------------------------------ Option B : Pedestal Console
def option_B():
    W, H, R, tilt = 190.0, 132.0, 18.0, 15.0
    p = make_head(W, H, R, white_depth=7.0, body_depth=15.0, accent=False, door=True)
    ref = head_ref(p)
    lift = 40.0
    tf = stands.head_transform(ref, tilt, lift=lift)
    z_bb = p["info"]["z_bb"]
    rear, n = rear_helpers(tf, z_bb, tilt)

    # foot
    foot = stadium_xy(156.0, 100.0, 0.0, 13.0, cy=8.0)
    foot = try_fillet(foot, ">Z", 3.0)

    # neck: rounded column from the foot up to the upper rear of the head (above the door)
    neck_w, neck_d = 46.0, 30.0
    neck_attach_local = 36.0                     # local y on head where neck centre meets the back
    ay, az = rear(neck_attach_local, 0.0)
    neck_top_y = ay + 4.0                        # lean: neck meets head slightly behind rear plane
    neck = cq.Workplane("XY", origin=(0, 0, 6.0)).center(0, 12.0).slot2D(neck_w, neck_d)\
        .workplane(offset=az - 6.0 + 30.0).center(0, neck_top_y - 12.0).slot2D(neck_w - 6.0, neck_d - 4.0).loft(ruled=True)
    stand = foot.union(neck)

    # saddle pad behind the head: block from neck top to rear face, spanning the upper back
    pad_lo = rear(14.0, 0.0)
    pad_hi = rear(56.0, 0.0)
    pad_lo_b = rear(14.0, 22.0)
    pad_hi_b = rear(56.0, 22.0)
    pad = stands.prism_x([pad_lo, pad_hi, pad_hi_b, pad_lo_b], -30.0, 30.0)
    pad = try_fillet(pad, "|X", 3.0)
    stand = stand.union(pad)
    try:
        stand = stand.edges("|Z").fillet(2.0)
    except Exception as e:
        print("neck fillet", e)

    # yoke: crossbar above the rear door, two side straps down the back (outside the door),
    # and a shelf under the head's bottom edge, so the head is carried, not just leaned on.
    def lbox(x0, x1, y0, y1, z0, z1):
        return stands.place(box(x0, x1, y0, y1, z0, z1), tf)
    zb0, zb1 = z_bb - 8.0, z_bb + 0.2
    yoke = lbox(-80.0, 80.0, 5.5, 16.0, zb0, zb1)
    for sx in (-1, 1):
        xa, xb = sorted((sx * 64.0, sx * 80.0))
        yoke = yoke.union(lbox(xa, xb, -H / 2 - 4.0, 16.0, zb0, zb1))
        yoke = yoke.union(lbox(xa, xb, -H / 2 - 4.0, -H / 2 + 0.2, zb0, -1.0))
    yoke = try_fillet(yoke, "|Z", 2.0)
    stand = stand.union(yoke)

    env = heads_envelope(W, H, R, 0.0, z_bb, grow=0.35)
    stand = stand.cut(stands.place(env, tf))

    asm = {"white": stands.place(p["white"], tf), "body": stands.place(p["body"], tf),
           "door": stands.place(p["door"], tf), "stand": stand,
           "panel": stands.place(panel_solid(), tf), "board": stands.place(board_solid(), tf)}
    prints = {"white_faceplate": p["white"].rotate((0, 0, 0), (1, 0, 0), 180),
              "black_body": on_bed(p["body"]),  # rear skin down, cavity up
              "black_door": on_bed(p["door"]),  # plate down
              "black_pedestal": stand}
    return asm, prints, dict(W=W, H=H, R=R, tilt=tilt, lift=lift, head=p["info"])


# ------------------------------------------------------------------ Option C : Studio Monolith / Easel
def option_C():
    W, H, R, tilt = 192.0, 138.0, 16.0, TILT
    p = make_head(W, H, R, white_depth=6.0, body_depth=16.0, accent=True, door=True)
    ref = head_ref(p)
    tf = stands.head_transform(ref, tilt)
    z_bb = p["info"]["z_bb"]
    rear, n = rear_helpers(tf, z_bb, tilt)

    # integral wedge behind the body: full width, flat on the desk, sloping back
    ww = W - 8.0
    def wpts(inset_side, inset_back, z_bot):
        pbf = rear(-H / 2 - 1.0 + inset_side, -0.6)
        ptf = rear(H / 2 - 26.0 - inset_side, -0.6)
        ptb = rear(H / 2 - 26.0 - inset_side, 6.0 - inset_back)
        pbb = rear(-H / 2 - 1.0 + inset_side, 62.0 - inset_back * 1.6)
        return [(pbf[0], z_bot), ptf, ptb, (pbb[0], z_bot)]
    wedge = stands.prism_x(wpts(0, 0, -1.0), -ww / 2, ww / 2)
    wedge = try_fillet(wedge, "|X", 5.0)
    try:
        wedge = wedge.edges("|Z").fillet(6.0)
    except Exception as e:
        print("wedge side fillet", e)
    # hollow the wedge from below: ~3 mm walls, open on the desk side
    inner_pts = wpts(7.0, 4.0, -2.0)
    cavity = stands.prism_x(inner_pts, -ww / 2 + 3.2, ww / 2 - 3.2)
    wedge = wedge.cut(cavity)
    # ribs across the hollow for stiffness
    for rx in (-60.0, 0.0, 60.0):
        rib = stands.prism_x(inner_pts, rx - 1.2, rx + 1.2)
        wedge = wedge.union(rib)
    # service tunnel through the wedge behind the door, so the door can be popped off
    from heads import DOOR_W, DOOR_H, DOOR_R, DOOR_CY
    tun = rrect_prism(DOOR_W + 8.0, DOOR_H + 8.0, DOOR_R + 4.0, 140.0, z_bb - 130.0, cy=DOOR_CY)
    wedge = wedge.cut(stands.place(tun, tf))
    body = stands.place(p["body"], tf).union(wedge)
    body = body.cut(box(-300, 300, -300, 300, -5, 0.0))

    asm = {"white": stands.place(p["white"], tf), "body": body, "accent": stands.place(p["accent"], tf),
           "door": stands.place(p["door"], tf),
           "panel": stands.place(panel_solid(), tf), "board": stands.place(board_solid(), tf)}
    prints = {"white_faceplate": p["white"].rotate((0, 0, 0), (1, 0, 0), 180),
              "black_accent_rim": on_bed(p["accent"].rotate((0, 0, 0), (1, 0, 0), 180)),
              "black_body_wedge": on_bed(body),
              "black_door": on_bed(p["door"])}  # plate down
    return asm, prints, dict(W=W, H=H, R=R, tilt=tilt, head=p["info"], body_asm=body)


OPTS = {"A": option_A, "B": option_B, "C": option_C}

if __name__ == "__main__":
    todo = sys.argv[1:] or ["A", "B", "C"]
    report = {}
    for k in todo:
        asm, prints, info = OPTS[k]()
        d = os.path.join(OUT, k); os.makedirs(d, exist_ok=True)
        rep = {}
        for name, obj in asm.items():
            exporters.export(obj, os.path.join(d, f"asm_{name}.stl"))
        for name, obj in prints.items():
            if obj is None:
                continue
            exporters.export(obj, os.path.join(d, f"print_{name}.stl"))
            rep[name] = dict(vol_cm3=round(obj.val().Volume() / 1000, 2), solids=len(obj.solids().vals()))
        for name, obj in asm.items():
            rep["asm_" + name] = dict(vol_cm3=round(obj.val().Volume() / 1000, 2), solids=len(obj.solids().vals()))
        report[k] = rep
        print(k, json.dumps(rep))
    with open(os.path.join(OUT, "volumes_%s.json" % "".join(todo)), "w") as f:
        json.dump(report, f, indent=1)

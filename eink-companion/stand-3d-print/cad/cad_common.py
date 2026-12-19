"""Shared geometry helpers + verified hardware dims for the Reachy e-ink desk stand options.
All units mm. Coordinate convention (design space, before print orientation):
  X = left->right as seen from the front, Y = bottom->top, Z = back->front (front face at +Z).
"""
import math
import cadquery as cq

# ---- Verified hardware (Waveshare 7.5inch e-Paper V2 datasheet, mechanical drawing p.5) ----
PANEL_W = 170.2
PANEL_H = 111.2
PANEL_T = 1.18
AA_W = 163.2
AA_H = 97.92
AA_LEFT = 3.5          # from panel left edge
AA_TOP = 3.5           # from panel top edge
AA_RIGHT = 3.5
AA_BOTTOM = PANEL_H - AA_TOP - AA_H   # 9.78, FPC edge
FPC_ROOT_X0 = 73.03    # from panel left edge
FPC_ROOT_W = 22.04
FPC_TAIL_L = 24.0

# ---- Driver board: SEENGREAT ESP32-C6 E-Paper Driver Board (wiki: 59 x 25.4) ----
PCB_L = 59.0
PCB_W = 25.4
PCB_T = 1.6            # assumed standard FR4
PCB_COMP_H = 5.0       # ESTIMATE tallest top-side parts incl. FPC connector / USB-C shell

CLEAR = 0.35           # panel perimeter clearance per side


def rrect_prism(w, h, r, depth, z0=0.0, cx=0.0, cy=0.0):
    return (cq.Workplane("XY", origin=(cx, cy, z0))
            .sketch().rect(w, h).vertices().fillet(r).finalize()
            .extrude(depth))


def rounded_slab(w, h, r, depth, z0=0.0, cx=0.0, cy=0.0, front_chamfer=0.0, back_chamfer=0.0):
    s = rrect_prism(w, h, r, depth, z0, cx, cy)
    if front_chamfer > 0:
        s = s.faces(">Z").edges().chamfer(front_chamfer)
    if back_chamfer > 0:
        s = s.faces("<Z").edges().chamfer(back_chamfer)
    return s


def box(x0, x1, y0, y1, z0, z1):
    return cq.Workplane("XY", origin=(x0, y0, z0)).box(x1 - x0, y1 - y0, z1 - z0, centered=(False, False, False))


def cyl_y(cx, cy0, cz, r, length):
    """Cylinder along +Y."""
    return cq.Workplane("XZ", origin=(cx, cy0 + length, cz)).circle(r).extrude(length)


def prism_x(points_yz, x0, x1):
    """Extrude a polygon given in (y,z) along X from x0 to x1."""
    wp = cq.Workplane("YZ", origin=(x0, 0, 0)).polyline(points_yz).close()
    return wp.extrude(-(x1 - x0))

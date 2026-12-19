#!/usr/bin/env python
"""Three Reachy Mini-inspired desk-stand options for the Waveshare 7.5in V2 e-paper panel
+ SEENGREAT ESP32-C6 driver board.
Run: /workspace/cqenv/bin/python build_options.py [A B C]

Design coordinates (head, before tilt): X left->right (front view), Y bottom->top, Z back->front,
white front face at Z=0.
Assembly coordinates (exported STLs): tilted TILT deg back, desk plane at Z=0, +Z up, front faces -Y.
"""
import math, os, sys, json
import cadquery as cq
from cadquery import exporters
from cad_common import *

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "options")

# ---------------- shared cassette layout ----------------
SKIN = 2.2
POCK_D = 1.6
ZB = -(SKIN + POCK_D)            # -3.8
PW = PANEL_W + 2 * CLEAR         # 170.9
PH = PANEL_H + 2 * CLEAR         # 111.9
PY0 = -PANEL_H / 2 - CLEAR
PY1 = PANEL_H / 2 + CLEAR
WIN_GROW = 0.5
WIN_W = AA_W + 2 * WIN_GROW
WIN_H = AA_H + 2 * WIN_GROW
AA_CY = PANEL_H / 2 - AA_TOP - AA_H / 2                  # +3.14
FPC_CX = (FPC_ROOT_X0 + FPC_ROOT_W / 2) - PANEL_W / 2    # -1.05
FPC_SLOT_W = 30.0

BOARD_X0 = FPC_CX - 16.0        # connector centre ~16 mm from USB end (photo-scaled estimate)
BOARD_X1 = BOARD_X0 + PCB_L
BOARD_YB = -47.5
BOARD_YT = BOARD_YB + PCB_W
PCB_TOP = ZB - 7.2              # component side faces the panel
PCB_BOT = PCB_TOP - PCB_T
USB_Y = (BOARD_YB + BOARD_YT) / 2
USB_Z = PCB_TOP - PCB_T / 2
TILT = 18.0


def bx(x0, x1, y0, y1, z0, z1):
    return box(min(x0, x1), max(x0, x1), min(y0, y1), max(y0, y1), min(z0, z1), max(z0, z1))


def rrect(w, h, r, z0, z1, cx=0.0, cy=0.0):
    return rrect_prism(w, h, r, z1 - z0, z0, cx, cy)


def window_cut(w=WIN_W, h=WIN_H, z0=-40, z1=1, r=1.0, cy=AA_CY):
    return (cq.Workplane("XY", origin=(0, cy, z0)).sketch().rect(w, h).vertices().fillet(r)
            .finalize().extrude(z1 - z0))


def panel_pocket():
    return bx(-PW / 2, PW / 2, PY0, PY1, ZB, -SKIN)


def fpc_channel_white(down_to):
    return bx(FPC_CX - FPC_SLOT_W / 2, FPC_CX + FPC_SLOT_W / 2, down_to, PY0 + 0.6, ZB - 0.01, -SKIN + 0.6)


def usb_side_cut(x_outer, z_from, z_to):
    return bx(x_outer - 5, BOARD_X0 - 1.0, USB_Y - 6.75, USB_Y + 6.75, z_from, z_to)


def cradle(floor, rail_top):
    t = 1.8
    cl = 0.4
    x0, x1 = BOARD_X0 - cl, BOARD_X1 + cl
    y0, y1 = BOARD_YB - cl, BOARD_YT + cl
    conn_a, conn_b = BOARD_X0 + 4.0, BOARD_X0 + 28.0
    parts = [
        bx(x0 - t, conn_a, y0 - t, y0, floor, rail_top),
        bx(conn_b, x1 + t, y0 - t, y0, floor, rail_top),
        bx(x0 - t, x1 + t, y1, y1 + t, floor, rail_top),
        bx(x1, x1 + t, y0, y1, floor, rail_top),
        bx(x0, conn_a, y0, y0 + 1.0, floor, PCB_BOT),
        bx(conn_b, x1, y0, y0 + 1.0, floor, PCB_BOT),
        bx(x0, x1, y1 - 1.0, y1, floor, PCB_BOT),
        bx(x0 - t, x0, y0, USB_Y - 6.0, floor, rail_top),
        bx(x0 - t, x0, USB_Y + 6.0, y1, floor, rail_top),
    ]
    s = parts[0]
    for p in parts[1:]:
        s = s.union(p)
    return s


def panel_pads(floor, pad_top=ZB - 0.3):
    s = None
    for px in (-PW / 2 + 7, PW / 2 - 7):
        for py in (PY0 + 4.5, PY1 - 6):
            p = bx(px - 3, px + 3, py - 2.5, py + 2.5, floor, pad_top)
            s = p if s is None else s.union(p)
    return s


# ---------------- reference hardware ----------------
def panel_solid():
    return bx(-PANEL_W / 2, PANEL_W / 2, -PANEL_H / 2, PANEL_H / 2, -SKIN - PANEL_T, -SKIN)


def active_area_solid():
    return bx(-AA_W / 2, AA_W / 2, AA_CY - AA_H / 2, AA_CY + AA_H / 2, -SKIN - 0.05, -SKIN + 0.01)


def board_solid():
    b = bx(BOARD_X0, BOARD_X1, BOARD_YB, BOARD_YT, PCB_BOT, PCB_TOP)
    usb = bx(BOARD_X0 - 2.1, BOARD_X0 + 5.5, USB_Y - 4.5, USB_Y + 4.5, PCB_TOP, PCB_TOP + 3.3)
    conn = bx(BOARD_X0 + 5.5, BOARD_X0 + 26.5, BOARD_YB - 0.6, BOARD_YB + 5.5, PCB_TOP, PCB_TOP + 2.6)
    return b.union(usb).union(conn)


def ribbon_solid():
    """Approximate folded ribbon: leaves panel bottom edge, goes down, U-turns rearward (R~3.5),
    and runs up behind into the board connector."""
    zf = -SKIN - PANEL_T + 0.15
    x0, x1 = FPC_CX - 11.0, FPC_CX + 11.0
    yb = -PANEL_H / 2
    pts = []
    # centreline in (y,z)
    R = 3.6
    yc = yb - 2.0 - R       # centre of U turn
    zc = zf - R
    path = [(yb + 0.5, zf), (yb - 2.0, zf)]
    for i in range(1, 19):
        a = -math.pi / 2 - math.pi * i / 18  # from bottom point around to top back
        path.append((yc + R * math.cos(a) * 0 - R * math.sin(a + math.pi / 2) , 0))
    return None


# ============================================================ OPTION A : Companion Pod
def option_A():
    W, H, R = 194.0, 136.0, 20.0
    white_depth = 7.0
    z_wb = -white_depth
    lip_t = 2.6
    face = rrect(W, H, R, z_wb, 0.0)
    face = face.faces(">Z").edges().chamfer(0.8)
    # lip recess in the back of the white shell that receives the black forward lip
    rec_out_w, rec_out_h, rec_r = W - 2 * 2.4, H - 2 * 2.4, R - 2.4
    recess = rrect(rec_out_w, rec_out_h, rec_r, z_wb - 0.01, ZB)
    face = face.cut(recess)
    face = face.cut(panel_pocket())
    face = face.cut(window_cut())
    face = face.cut(fpc_channel_white(PY0 - 5.0))
    face = face.cut(usb_side_cut(-W / 2, USB_Z - 4.0, ZB + 0.01))

    # black body: same outer profile, sits behind the white shell
    body_depth = 16.0
    z_bb = z_wb - body_depth
    body = rrect(W, H, R, z_bb, z_wb)
    # forward lip
    lip_cl = 0.3
    pass
    lip = rrect(rec_out_w - 2 * lip_cl, rec_out_h - 2 * lip_cl, rec_r - lip_cl, z_wb - 0.01, ZB)
    body = body.union(lip)
    # hollow: cavity from the front through lip
    cav_floor = z_bb + 2.6
    cav_w, cav_h = PW + 8.0, PH + 14.0
    cav = rrect(cav_w, cav_h, 6.0, cav_floor, ZB + 0.01)
    body = body.cut(cav)
    body = body.union(cradle(cav_floor, ZB - 0.6))
    body = body.union(panel_pads(cav_floor))
    body = body.cut(usb_side_cut(-W / 2, USB_Z - 4.0, ZB + 0.01))
    return face, body, dict(W=W, H=H, z_wb=z_wb, z_bb=z_bb, cav_floor=cav_floor)


if __name__ == "__main__":
    os.makedirs(OUT, exist_ok=True)
    f, r, info = option_A()
    d = os.path.join(OUT, "A"); os.makedirs(d, exist_ok=True)
    exporters.export(f, os.path.join(d, "white_faceplate.stl"))
    exporters.export(r, os.path.join(d, "black_body.stl"))
    print(info, round(f.val().Volume() / 1000, 1), round(r.val().Volume() / 1000, 1))

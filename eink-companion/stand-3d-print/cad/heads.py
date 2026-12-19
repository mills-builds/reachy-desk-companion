"""Shared display-head builders. Head coords: X right, Y up, Z toward viewer, white front face Z=0."""
import math
import cadquery as cq
from cad_common import *
from build_options import (bx, rrect, window_cut, panel_pocket, fpc_channel_white, usb_side_cut,
                           cradle, panel_pads, SKIN, ZB, PW, PH, PY0, PY1, WIN_W, WIN_H, AA_CY,
                           FPC_CX, FPC_SLOT_W, BOARD_X0, BOARD_X1, BOARD_YB, BOARD_YT, PCB_TOP, PCB_BOT,
                           USB_Y, USB_Z)

CAV_W, CAV_H, CAV_R = PW + 8.0, PH + 16.0, 6.0
DOOR_W, DOOR_H, DOOR_R = 112.0, 62.0, 8.0
DOOR_CY = -27.0
DOOR_T = 1.4   # rebate leaves a 1.2 mm ledge in the 2.6 mm rear skin


def make_head(W, H, R, white_depth=7.0, body_depth=16.0, lip_depth=3.2, accent=False, door=True,
              back_round=2.5):
    """Returns dict(white=..., body=..., door=... or None, info=...)."""
    z_wb = -white_depth
    z_bb = z_wb - body_depth
    cav_floor = z_bb + 2.6

    # ---------------- white front shell ----------------
    face = rrect(W, H, R, z_wb, 0.0)
    face = face.faces(">Z").edges().chamfer(0.8)
    # recess receiving the black lip / accent frame (starts at the panel-pocket floor)
    ro_w, ro_h, ro_r = W - 4.8, H - 4.8, R - 2.4
    face = face.cut(rrect(ro_w, ro_h, ro_r, z_wb - 0.01, ZB))
    face = face.cut(panel_pocket())
    if not accent:
        face = face.cut(window_cut())
    # accent: the enlarged opening is cut later (separate drop-in rim)
    face = face.cut(fpc_channel_white(PY0 - 5.0))
    face = face.cut(usb_side_cut(-W / 2, USB_Z - 4.0, ZB + 0.01))
    # snap grooves: 2 per side, in the recess side walls
    snap_ys = [-32.0, 32.0]
    groove_z0, groove_z1 = z_wb + 1.2, z_wb + 2.8
    for sy in snap_ys:
        for sx in (-1, 1):
            xa = sx * (ro_w / 2 - 0.05)
            xb = sx * (ro_w / 2 + 0.9)
            face = face.cut(bx(xa, xb, sy - 5.5, sy + 5.5, groove_z0, groove_z1))

    parts = {"white": face}

    # ---------------- black rear body ----------------
    body = rrect(W, H, R, z_bb, z_wb)
    try:
        body = body.faces("<Z").edges().fillet(back_round)
    except Exception as e:
        print("back fillet failed", e)
    lip_cl = 0.3
    lw, lh, lr = ro_w - 2 * lip_cl, ro_h - 2 * lip_cl, ro_r - lip_cl
    lip_front = ZB   # accent rim is a separate stepped frame (see below)
    lip = rrect(lw, lh, lr, z_wb - 0.01, lip_front)
    body = body.union(lip)
    body = body.cut(rrect(CAV_W, CAV_H, CAV_R, cav_floor, lip_front + 0.01))
    accent_rim = None
    if accent:
        # Accent rim (Reachy visor ring): a SEPARATE black frame dropped into the enlarged white
        # opening from the front, AFTER the glass is loaded from the rear. It rests on the white
        # panel-pocket ledge (outer border) and on the glass's inactive border, never on the body,
        # so the glass can always be installed. Retained by 0.1 mm friction / thin tape dots.
        ow, oh = PANEL_W + 1.6, PANEL_H + 1.6          # enlarged white opening
        parts["white"] = parts["white"].cut(window_cut(ow, oh, z0=-SKIN, z1=1, r=2.0))  # only through the front skin: pocket walls stay
        rim = rrect(ow - 0.4, oh - 0.4, 1.8, -SKIN + 0.1, -0.6, cy=AA_CY)
        rim = rim.cut(window_cut())
        accent_rim = rim
    # board tray: 2 mm plate in front of the rear skin, anchored to the cavity side walls,
    # so the cradle stays attached when the rear service opening removes the floor under it.
    # tray lifted clear of the door plug (plug reaches cav_floor + 1.2)
    tray_z0 = cav_floor + 1.6
    tray_z1 = tray_z0 + 2.0
    tx0, tx1 = BOARD_X0 - 0.4 - 1.8 - 1.0, BOARD_X1 + 0.4 + 1.8 + 1.0
    ty0, ty1 = BOARD_YB - 0.4 - 1.8 - 1.0, BOARD_YT + 0.4 + 1.8 + 1.0
    tray = bx(-CAV_W / 2 - 1.0, CAV_W / 2 + 1.0, ty0, ty1, tray_z0, tray_z1)
    tray = tray.union(bx(tx0, tx1, -CAV_H / 2 - 1.0, ty0 + 0.1, tray_z0, tray_z1))
    # opening under the board (service access + underside clearance)
    tray = tray.cut(bx(BOARD_X0 + 3.0, BOARD_X1 - 3.0, BOARD_YB + 3.0, BOARD_YT - 3.0, tray_z0 - 0.1, tray_z1 + 0.1))
    # posts tying the raised tray back to the rear skin (outside the door opening)
    for px in (-CAV_W / 2 + 3.0, CAV_W / 2 - 3.0):
        tray = tray.union(bx(px - 3.0, px + 3.0, ty0, ty1, cav_floor, tray_z0 + 0.01))
    body = body.union(tray)
    body = body.union(cradle(tray_z1 - 0.01, ZB - 0.6))
    body = body.union(panel_pads(cav_floor))
    body = body.cut(usb_side_cut(-W / 2, USB_Z - 4.0, lip_front + 0.01))
    # snap beads on lip side faces
    for sy in snap_ys:
        for sx in (-1, 1):
            xa = sx * (lw / 2 - 0.6)
            xb = sx * (lw / 2 + 0.6)
            bead = bx(xa, xb, sy - 4.5, sy + 4.5, groove_z0 + 0.25, groove_z1 - 0.25)
            body = body.union(bead)

    door_part = None
    if door:
        # rear service opening + rebate
        body = body.cut(rrect(DOOR_W, DOOR_H, DOOR_R, z_bb - 0.01, cav_floor + 0.01, cy=DOOR_CY))
        body = body.cut(rrect(DOOR_W + 5.0, DOOR_H + 5.0, DOOR_R + 2.5, z_bb - 0.01, z_bb + DOOR_T, cy=DOOR_CY))
        d = rrect(DOOR_W + 5.0 - 0.6, DOOR_H + 5.0 - 0.6, DOOR_R + 2.2, z_bb, z_bb + DOOR_T, cy=DOOR_CY)
        # plug that enters the opening to locate the door
        plug = rrect(DOOR_W - 0.6, DOOR_H - 0.6, DOOR_R - 0.3, z_bb + DOOR_T - 0.01, cav_floor + 1.2, cy=DOOR_CY)
        plug = plug.cut(rrect(DOOR_W - 0.6 - 3.2, DOOR_H - 0.6 - 3.2, max(DOOR_R - 1.9, 1.0), z_bb + DOOR_T - 0.02, cav_floor + 1.3, cy=DOOR_CY))
        d = d.union(plug)
        # snap beads on plug outer sides (top & bottom edges)
        for sy in (-1, 1):
            yy = DOOR_CY + sy * (DOOR_H / 2 - 0.3)
            bead = bx(-14, 14, yy - sy * 0.0, yy + sy * 0.55, cav_floor + 0.05, cav_floor + 0.8)
            d = d.union(bead)
        # finger notch at the bottom edge of the door rebate
        notch = bx(-9, 9, DOOR_CY - DOOR_H / 2 - 2.5 - 5.0, DOOR_CY - DOOR_H / 2 - 2.5 + 1.0, z_bb - 0.01, z_bb + DOOR_T)
        body = body.cut(notch)
        door_part = d

    parts["body"] = body
    parts["door"] = door_part
    parts["accent"] = accent_rim
    parts["info"] = dict(W=W, H=H, R=R, z_wb=z_wb, z_bb=z_bb, cav_floor=cav_floor, lip_front=lip_front)
    return parts

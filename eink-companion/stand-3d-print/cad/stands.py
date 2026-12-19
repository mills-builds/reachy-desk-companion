"""Stand / base builders and placement helpers.
Assembly coords: desk at Z=0, +Z up, front faces -Y.
Head coords: X right, Y up, Z toward viewer, white front face Z=0."""
import math
import cadquery as cq
from cad_common import *


def head_transform(ref, tilt, lift=0.0, y_shift=0.0):
    """Return (angle, dy, dz) such that placed = ref.rotate(angle).translate(dy,dz).
    ref is the union of all head parts, so every part gets the same placement."""
    ang = 90.0 - tilt
    r = ref.rotate((0, 0, 0), (1, 0, 0), ang)
    bb = r.val().BoundingBox()
    return ang, y_shift - (bb.ymin + bb.ymax) / 2.0, lift - bb.zmin


def place(obj, tf):
    ang, dy, dz = tf
    return obj.rotate((0, 0, 0), (1, 0, 0), ang).translate((0, dy, dz))


def to_asm(y, z, tf):
    """Map head-local (y,z) to assembly (y,z)."""
    ang, dy, dz = tf
    a = math.radians(ang)
    return (y * math.cos(a) - z * math.sin(a) + dy, y * math.sin(a) + z * math.cos(a) + dz)


def prism_x(points_yz, x0, x1):
    return cq.Workplane("YZ", origin=(x0, 0, 0)).polyline(points_yz).close().extrude(x1 - x0)

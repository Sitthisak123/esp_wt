"""
src/utils/silhouette.py
Close-Aim Target Silhouette Outline Generator for War Thunder Ground Vehicles

Generates continuous 2D vector silhouette outlines around enemy tanks using:
1. Animated Pose Dagor GeomNodeTree / DamageModel bones (Hull, Tracks, Turret, Gun Mask)
2. Gun Barrel & Muzzle 3D Geometry
3. 3D Oriented Bounding Box (OBB) Fallback Vertices
4. 2D Monotone-Chain Convex Hull & QPainterPath Boolean Union
"""

import math
import struct
from typing import Optional, Tuple, List

from PyQt5.QtCore import QPointF, QRectF
from PyQt5.QtGui import QPainterPath, QPolygonF

from src.utils.mul import (
    world_to_screen,
    get_unit_bone_trees,
    _read_dagor_node_names,
    OFF_UNIT_BBMIN,
    OFF_UNIT_BBMAX,
)


def convex_hull_2d(points: List[Tuple[float, float]]) -> List[Tuple[float, float]]:
    """
    Computes 2D Convex Hull of a list of points using Andrew's Monotone Chain algorithm.
    Runs in O(N log N) time, returns vertices in counter-clockwise order.
    """
    pts = sorted(set(points))
    if len(pts) <= 2:
        return pts

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)

    upper = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)

    return lower[:-1] + upper[:-1]


def build_target_silhouette_path(
    scanner,
    u_ptr: int,
    pos: Tuple[float, float, float],
    rot: Tuple[float, ...],
    view_matrix,
    screen_w: int,
    screen_h: int,
    barrel_data: Optional[Tuple[Tuple[float, float, float], Tuple[float, float, float]]] = None,
    bmin: Optional[Tuple[float, float, float]] = None,
    bmax: Optional[Tuple[float, float, float]] = None,
) -> Optional[QPainterPath]:
    """
    Constructs a merged QPainterPath representing the 2D exterior silhouette outline
    of the target ground vehicle (Hull, Turret, and Barrel).
    """
    if not u_ptr or not scanner or not pos or not rot or not view_matrix:
        return None

    hull_pts_2d: List[Tuple[float, float]] = []
    turret_pts_2d: List[Tuple[float, float]] = []
    barrel_pts_2d: List[Tuple[float, float]] = []

    # 1. Bounding box fallback & local turret split height
    if not (bmin and bmax):
        bmin_data = scanner.read_mem(u_ptr + OFF_UNIT_BBMIN, 12) if OFF_UNIT_BBMIN else None
        bmax_data = scanner.read_mem(u_ptr + OFF_UNIT_BBMAX, 12) if OFF_UNIT_BBMAX else None
        if bmin_data and bmax_data and len(bmin_data) == 12 and len(bmax_data) == 12:
            bmin_cand = struct.unpack("<fff", bmin_data)
            bmax_cand = struct.unpack("<fff", bmax_data)
            dx = bmax_cand[0] - bmin_cand[0]
            dy = bmax_cand[1] - bmin_cand[1]
            dz = bmax_cand[2] - bmin_cand[2]
            if 0.5 < dx < 50.0 and 0.2 < dy < 20.0 and 0.5 < dz < 50.0:
                bmin, bmax = bmin_cand, bmax_cand

    y_split = 1.2
    if bmin and bmax and bmax[1] > bmin[1]:
        y_split = bmin[1] + (bmax[1] - bmin[1]) * 0.45

    # 2. Add 8 Hull OBB base corners to ensure complete hull boundary
    if bmin and bmax:
        y_hull_top = min(y_split, bmin[1] + (bmax[1] - bmin[1]) * 0.50)
        for x in (bmin[0], bmax[0]):
            for y in (bmin[1], y_hull_top):
                for z in (bmin[2], bmax[2]):
                    wx = x * rot[0] + y * rot[3] + z * rot[6] + pos[0]
                    wy = x * rot[1] + y * rot[4] + z * rot[7] + pos[1]
                    wz = x * rot[2] + y * rot[5] + z * rot[8] + pos[2]
                    scr = world_to_screen(view_matrix, wx, wy, wz, screen_w, screen_h)
                    if scr and scr[2] > 0 and -100 <= scr[0] <= screen_w + 100 and -100 <= scr[1] <= screen_h + 100:
                        hull_pts_2d.append((scr[0], scr[1]))

    # 3. Read Animated Pose Dagor GeomNodeTree / DamageModel bones
    try:
        tb, ta = get_unit_bone_trees(scanner, u_ptr)
        if tb and ta:
            cnt_raw = scanner.read_mem(tb + 0x10, 2)
            cnt = struct.unpack("<H", cnt_raw)[0] if cnt_raw and len(cnt_raw) == 2 else 0
            if 0 < cnt < 1000:
                node_strings = _read_dagor_node_names(scanner, tb, cnt)
                raw_anim = scanner.read_mem(ta + 0x30, cnt * 64)
                if raw_anim and len(raw_anim) == cnt * 64:
                    for i in range(cnt):
                        name = node_strings[i] if i < len(node_strings) else ""
                        if any(bad in name for bad in ("optic", "sight", "camera", "antenna", "flame", "light", "root", "emtr_fire")):
                            continue
                        lx, ly, lz = struct.unpack_from("<fff", raw_anim, i * 64 + 0x30)
                        if not math.isfinite(lx) or abs(lx) > 20.0 or abs(ly) > 12.0 or abs(lz) > 20.0:
                            continue

                        # Local -> World
                        wx = lx * rot[0] + ly * rot[3] + lz * rot[6] + pos[0]
                        wy = lx * rot[1] + ly * rot[4] + lz * rot[7] + pos[1]
                        wz = lx * rot[2] + ly * rot[5] + lz * rot[8] + pos[2]

                        scr = world_to_screen(view_matrix, wx, wy, wz, screen_w, screen_h)
                        if scr and scr[2] > 0 and -100 <= scr[0] <= screen_w + 100 and -100 <= scr[1] <= screen_h + 100:
                            is_turret = any(k in name for k in ("turret", "gun_mask", "cupola", "breech", "cls_gun", "gunner")) or (ly >= y_split and abs(lz) < 1.6)
                            if is_turret:
                                turret_pts_2d.append((scr[0], scr[1]))
                            else:
                                hull_pts_2d.append((scr[0], scr[1]))
    except Exception:
        pass

    # 4. Gun Barrel 3D Quad Projection
    if barrel_data and barrel_data[0] and barrel_data[1]:
        try:
            b_start, b_end = barrel_data
            dx = b_end[0] - b_start[0]
            dy = b_end[1] - b_start[1]
            dz = b_end[2] - b_start[2]
            blen = math.sqrt(dx * dx + dy * dy + dz * dz)
            if blen >= 0.3:
                # Perpendicular horizontal vector
                px = -dz / blen
                pz = dx / blen
                radius = 0.10  # 10 cm barrel radius
                for sign in (-1.0, 1.0):
                    c1 = (b_start[0] + px * radius * sign, b_start[1] + radius * 0.5 * sign, b_start[2] + pz * radius * sign)
                    c2 = (b_end[0] + px * radius * sign, b_end[1] + radius * 0.5 * sign, b_end[2] + pz * radius * sign)
                    for c in (c1, c2):
                        scr = world_to_screen(view_matrix, c[0], c[1], c[2], screen_w, screen_h)
                        if scr and scr[2] > 0 and -100 <= scr[0] <= screen_w + 100 and -100 <= scr[1] <= screen_h + 100:
                            barrel_pts_2d.append((scr[0], scr[1]))
        except Exception:
            pass

    # 5. Form individual convex polygons and combine via Boolean Union
    union_path = QPainterPath()

    if len(hull_pts_2d) >= 3:
        poly_hull = convex_hull_2d(hull_pts_2d)
        p = QPainterPath()
        p.addPolygon(QPolygonF([QPointF(x, y) for x, y in poly_hull]))
        p.closeSubpath()
        union_path = p

    if len(turret_pts_2d) >= 3:
        poly_turret = convex_hull_2d(turret_pts_2d)
        p = QPainterPath()
        p.addPolygon(QPolygonF([QPointF(x, y) for x, y in poly_turret]))
        p.closeSubpath()
        union_path = union_path.united(p) if not union_path.isEmpty() else p

    if len(barrel_pts_2d) >= 3:
        poly_barrel = convex_hull_2d(barrel_pts_2d)
        p = QPainterPath()
        p.addPolygon(QPolygonF([QPointF(x, y) for x, y in poly_barrel]))
        p.closeSubpath()
        union_path = union_path.united(p) if not union_path.isEmpty() else p

    if union_path.isEmpty():
        return None

    # Viewport culling: only return if the silhouette bounds intersect the screen
    screen_rect = QRectF(0.0, 0.0, float(screen_w), float(screen_h))
    if not union_path.boundingRect().intersects(screen_rect):
        return None

    return union_path

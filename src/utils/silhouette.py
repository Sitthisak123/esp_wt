"""
src/utils/silhouette.py
High-Fidelity Close-Aim Target Silhouette Outline Generator for War Thunder Ground Vehicles

Generates continuous, high-polygon 2D vector silhouette outlines around enemy tanks using:
1. Fine-grained Anatomical Bone Clustering (Tracks, Glacis, Fenders, Hull, Turret, Cupola, Mantlet)
2. Volumetric Surface Point Expansion for Physical Armor Panels and Wheels
3. Multi-Segment Barrel Tube and Muzzle Brake Geometry
4. 2D Monotone-Chain Convex Hull per Cluster & QPainterPath Boolean Union
5. Viewport Culling & Sub-millisecond Execution
"""

import math
import struct
from typing import Optional, Tuple, List, Dict

from PyQt5.QtCore import QPointF, QRectF
from PyQt5.QtGui import QPainterPath, QPolygonF

from src.utils.mul import (
    world_to_screen,
    get_unit_bone_trees,
    _read_dagor_node_names,
    OFF_UNIT_BBMIN,
    OFF_UNIT_BBMAX,
)

# Global node name cache to eliminate repeated C-string parsing across frames
_NODE_NAME_CACHE: Dict[int, List[str]] = {}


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
    Constructs a high-polygon, merged QPainterPath representing the detailed 2D exterior
    silhouette outline of the target ground vehicle.
    """
    if not u_ptr or not scanner or not pos or not rot or not view_matrix:
        return None

    # 16 distinct anatomical clusters to preserve concave recesses and curves
    clusters: Dict[str, List[Tuple[float, float]]] = {
        "track_l_front": [],
        "track_l_mid": [],
        "track_l_rear": [],
        "track_r_front": [],
        "track_r_mid": [],
        "track_r_rear": [],
        "glacis_front": [],
        "hull_side_l": [],
        "hull_side_r": [],
        "engine_deck": [],
        "turret_front": [],
        "turret_rear": [],
        "turret_cupola": [],
        "gun_mantlet": [],
        "barrel_tube": [],
        "barrel_muzzle": [],
    }

    def add_world_pt(c_name: str, wx: float, wy: float, wz: float):
        scr = world_to_screen(view_matrix, wx, wy, wz, screen_w, screen_h)
        if scr and scr[2] > 0 and -120 <= scr[0] <= screen_w + 120 and -120 <= scr[1] <= screen_h + 120:
            clusters[c_name].append((scr[0], scr[1]))

    def add_local_pt(c_name: str, lx: float, ly: float, lz: float):
        wx = lx * rot[0] + ly * rot[3] + lz * rot[6] + pos[0]
        wy = lx * rot[1] + ly * rot[4] + lz * rot[7] + pos[1]
        wz = lx * rot[2] + ly * rot[5] + lz * rot[8] + pos[2]
        add_world_pt(c_name, wx, wy, wz)

    tb, ta = get_unit_bone_trees(scanner, u_ptr)
    bones_loaded = False

    if tb and ta:
        cnt_raw = scanner.read_mem(tb + 0x10, 2)
        cnt = struct.unpack("<H", cnt_raw)[0] if cnt_raw and len(cnt_raw) == 2 else 0
        if 0 < cnt < 1000:
            # Cached node strings lookup
            node_strings = _NODE_NAME_CACHE.get(tb)
            if not node_strings or len(node_strings) != cnt:
                node_strings = _read_dagor_node_names(scanner, tb, cnt)
                if node_strings and len(node_strings) == cnt:
                    _NODE_NAME_CACHE[tb] = node_strings

            raw_anim = scanner.read_mem(ta + 0x30, cnt * 64)
            if raw_anim and len(raw_anim) == cnt * 64:
                bones_loaded = True
                for i in range(cnt):
                    name = node_strings[i] if node_strings and i < len(node_strings) else ""
                    if any(bad in name for bad in ("optic", "sight", "camera", "antenna", "flame", "light", "root", "emtr_fire")):
                        continue
                    lx, ly, lz = struct.unpack_from("<fff", raw_anim, i * 64 + 0x30)
                    if not math.isfinite(lx) or abs(lx) > 20.0 or abs(ly) > 12.0 or abs(lz) > 20.0:
                        continue

                    # 1. Left Track & Wheels
                    if "track_l" in name or "wheel_l" in name:
                        if lx >= 1.0:
                            c_name = "track_l_front"
                        elif lx <= -1.0:
                            c_name = "track_l_rear"
                        else:
                            c_name = "track_l_mid"
                        add_local_pt(c_name, lx, ly, lz)
                        add_local_pt(c_name, lx, ly + 0.18, lz)
                        add_local_pt(c_name, lx, ly - 0.18, lz)
                        if "wheel" in name or "sprocket" in name or "drive" in name:
                            add_local_pt(c_name, lx + 0.16, ly, lz)
                            add_local_pt(c_name, lx - 0.16, ly, lz)

                    # 2. Right Track & Wheels
                    elif "track_r" in name or "wheel_r" in name:
                        if lx >= 1.0:
                            c_name = "track_r_front"
                        elif lx <= -1.0:
                            c_name = "track_r_rear"
                        else:
                            c_name = "track_r_mid"
                        add_local_pt(c_name, lx, ly, lz)
                        add_local_pt(c_name, lx, ly + 0.18, lz)
                        add_local_pt(c_name, lx, ly - 0.18, lz)
                        if "wheel" in name or "sprocket" in name or "drive" in name:
                            add_local_pt(c_name, lx + 0.16, ly, lz)
                            add_local_pt(c_name, lx - 0.16, ly, lz)

                    # 3. Gun Mantlet / Breech Mask
                    elif "gun_mask" in name or "cannon" in name or "cls_gun" in name:
                        c_name = "gun_mantlet"
                        add_local_pt(c_name, lx, ly, lz)
                        add_local_pt(c_name, lx + 0.25, ly, lz)
                        add_local_pt(c_name, lx, ly + 0.20, lz)
                        add_local_pt(c_name, lx, ly - 0.12, lz)

                    # 4. Turret & Commander Cupola
                    elif "turret" in name or "cupola" in name:
                        if "cupola" in name or "commander" in name:
                            c_name = "turret_cupola"
                            add_local_pt(c_name, lx, ly, lz)
                            add_local_pt(c_name, lx, ly + 0.22, lz)
                            add_local_pt(c_name, lx + 0.15, ly + 0.10, lz)
                            add_local_pt(c_name, lx - 0.15, ly + 0.10, lz)
                        elif lx >= 0.2:
                            c_name = "turret_front"
                            add_local_pt(c_name, lx, ly, lz)
                            add_local_pt(c_name, lx, ly + 0.12, lz)
                            add_local_pt(c_name, lx + 0.15, ly, lz)
                        else:
                            c_name = "turret_rear"
                            add_local_pt(c_name, lx, ly, lz)
                            add_local_pt(c_name, lx, ly + 0.12, lz)
                            add_local_pt(c_name, lx - 0.15, ly, lz)

                    # 5. Superstructure / Casemate
                    elif "superstructure" in name:
                        c_name = "turret_front" if lx >= 0 else "turret_rear"
                        add_local_pt(c_name, lx, ly, lz)
                        add_local_pt(c_name, lx, ly + 0.15, lz)

                    # 6. Body / Hull / Glacis / Fenders
                    elif "body" in name or "cls_body" in name or "ex_decor" in name:
                        if lx >= 0.7:
                            c_name = "glacis_front"
                            add_local_pt(c_name, lx, ly, lz)
                            add_local_pt(c_name, lx + 0.25, ly - 0.15, lz)
                        elif lx <= -0.7:
                            c_name = "engine_deck"
                            add_local_pt(c_name, lx, ly, lz)
                            add_local_pt(c_name, lx - 0.20, ly, lz)
                        else:
                            c_name = "hull_side_l" if lz > 0 else "hull_side_r"
                            add_local_pt(c_name, lx, ly, lz)
                            add_local_pt(c_name, lx, ly + 0.15, lz)

                    else:
                        # Dynamic spatial classification
                        if ly >= 1.4:
                            add_local_pt("turret_front" if lx >= 0 else "turret_rear", lx, ly, lz)
                        elif lz > 0.8:
                            add_local_pt("track_l_mid", lx, ly, lz)
                        elif lz < -0.8:
                            add_local_pt("track_r_mid", lx, ly, lz)
                        else:
                            add_local_pt("hull_side_l" if lz >= 0 else "hull_side_r", lx, ly, lz)

    # Emergency fallback only if no DM bones could be loaded
    if not bones_loaded and bmin and bmax:
        y_split = bmin[1] + (bmax[1] - bmin[1]) * 0.45
        for x in (bmin[0], bmax[0]):
            for y in (bmin[1], y_split):
                for z in (bmin[2], bmax[2]):
                    add_local_pt("glacis_front" if x > 0 else "engine_deck", x, y, z)
        turret_w = (bmax[2] - bmin[2]) * 0.35
        for x in (-0.5, 0.8):
            for y in (y_split, bmax[1]):
                for z in (-turret_w, turret_w):
                    add_local_pt("turret_front" if x > 0 else "turret_rear", x, y, z)

    # 7. Multi-Segment Gun Barrel Tube & Muzzle Brake
    if barrel_data and barrel_data[0] and barrel_data[1]:
        try:
            b_start, b_end = barrel_data
            dx = b_end[0] - b_start[0]
            dy = b_end[1] - b_start[1]
            dz = b_end[2] - b_start[2]
            blen = math.sqrt(dx * dx + dy * dy + dz * dz)
            if blen >= 0.3:
                px = -dz / blen
                pz = dx / blen
                r = 0.08  # 8cm cylinder radius
                # Multi-segment barrel steps
                for step in (0.0, 0.2, 0.4, 0.6, 0.8, 0.95):
                    bx = b_start[0] + dx * step
                    by = b_start[1] + dy * step
                    bz = b_start[2] + dz * step
                    for s in (-1.0, 1.0):
                        add_world_pt("barrel_tube", bx + px * r * s, by + r * 0.5 * s, bz + pz * r * s)
                        add_world_pt("barrel_tube", bx + px * r * s, by - r * 0.5 * s, bz + pz * r * s)
                # Muzzle brake
                rm = 0.14
                for s in (-1.0, 1.0):
                    add_world_pt("barrel_muzzle", b_end[0] + px * rm * s, b_end[1] + rm * 0.6 * s, b_end[2] + pz * rm * s)
                    add_world_pt("barrel_muzzle", b_end[0] + px * rm * s, b_end[1] - rm * 0.6 * s, b_end[2] + pz * rm * s)
                    add_world_pt("barrel_muzzle", b_end[0] - dx * 0.05 + px * rm * s, b_end[1] + rm * 0.6 * s, b_end[2] - dz * 0.05 + pz * rm * s)
        except Exception:
            pass

    # 8. Union all active anatomical clusters into high-polygon contour
    union_path = QPainterPath()

    for pts in clusters.values():
        if len(pts) >= 3:
            poly = convex_hull_2d(pts)
            p = QPainterPath()
            p.addPolygon(QPolygonF([QPointF(x, y) for x, y in poly]))
            p.closeSubpath()
            union_path = union_path.united(p) if not union_path.isEmpty() else p

    if union_path.isEmpty():
        return None

    # Viewport culling
    screen_rect = QRectF(0.0, 0.0, float(screen_w), float(screen_h))
    if not union_path.boundingRect().intersects(screen_rect):
        return None

    return union_path

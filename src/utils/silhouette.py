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


BAD_SILHOUETTE_SUBSTRINGS = (
    "optic", "sight", "camera", "antenna", "phx", "aerial", "flag", "wire",
    "flame", "light", "root", "emtr", "smoke", "exhaust", "sound", "radio",
    "hit", "collision", "commander_panoramic"
)

INTERNAL_DM_SUBSTRINGS = (
    "ammo", "fuel", "engine", "transmission", "radiator",
    "driver", "gunner", "loader", "commander_dm", "drive_shaft"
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
    Constructs a high-polygon, merged QPainterPath representing the detailed 2D exterior
    silhouette outline of the target ground vehicle.
    """
    if not u_ptr or not scanner or not pos or not rot or not view_matrix:
        return None

    # 7 high-fidelity anatomical volumes for maximum polygon detail and crisp contour steps:
    # 1. upper_hull (Sloped Front Glacis, Mudguards, Flat Engine Deck)
    # 2. driver_cab (Stepped Driver Front Visor & Cabin Plate under the barrel)
    # 3. turret (Turret Front Face, Roof, Mantlet Shield)
    # 4. stowage_bin (Rear Turret Stowage Box / Rommelkiste / Bustle Rack)
    # 5. cupola (Multi-point Commander Cupola Dome)
    # 6. tracks (Multi-point Circular Drive Sprocket, Roadwheels, Idler Wheel)
    # 7. barrel (Tapered Multi-segment Tube & Dual-Baffle Muzzle Brake)
    clusters: Dict[str, List[Tuple[float, float]]] = {
        "upper_hull": [],
        "driver_cab": [],
        "turret": [],
        "stowage_bin": [],
        "cupola": [],
        "tracks": [],
        "barrel": [],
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

    max_allowed_y = (bmax[1] + 0.05) if bmax else 10.0
    min_allowed_y = (bmin[1] - 0.02) if bmin else -5.0
    y_ground = bmin[1] if bmin else 0.0
    y_fender = (bmin[1] + (bmax[1] - bmin[1]) * 0.40) if (bmin and bmax) else 1.05
    y_deck = (bmin[1] + (bmax[1] - bmin[1]) * 0.50) if (bmin and bmax) else 1.30
    x_len = (bmax[0] - bmin[0]) if (bmin and bmax) else 6.0
    x_t_center = (bmin[0] + x_len * 0.48) if (bmin and bmax) else 0.0
    x_t_front = (x_t_center + x_len * 0.18) if (bmin and bmax) else 1.0
    x_t_rear = (x_t_center - x_len * 0.16) if (bmin and bmax) else -1.0

    # High-poly geometric anchors for crisp steps, curved wheels, and distinct silhouettes
    if bmin and bmax:
        for z in (bmin[2], bmax[2]):
            # 1. Driver Cabin & Visor Plate (creates distinct stepped shape directly under barrel)
            add_local_pt("driver_cab", x_t_front + 0.45, y_deck + 0.12, z)
            add_local_pt("driver_cab", x_t_front + 0.45, y_fender, z)
            add_local_pt("driver_cab", x_t_front - 0.10, y_deck + 0.12, z)
            add_local_pt("driver_cab", x_t_front - 0.10, y_fender - 0.10, z)
            add_local_pt("driver_cab", x_t_front + 0.45, y_fender - 0.10, z)

            # 2. Upper Hull (Angled nose beak, sloped glacis, mudguards, flat engine deck)
            add_local_pt("upper_hull", bmax[0], y_fender, z)
            add_local_pt("upper_hull", bmax[0] + 0.08, y_fender - 0.15, z)
            add_local_pt("upper_hull", bmax[0] * 0.90, y_ground + 0.65, z)
            add_local_pt("upper_hull", bmax[0] * 0.75, y_ground + 0.15, z)
            add_local_pt("upper_hull", x_t_front + 0.45, y_fender, z)
            add_local_pt("upper_hull", x_t_rear, y_deck, z)
            add_local_pt("upper_hull", bmin[0] + 0.30, y_deck, z)
            add_local_pt("upper_hull", bmin[0], y_fender, z)
            add_local_pt("upper_hull", bmin[0] - 0.08, y_fender - 0.20, z)
            add_local_pt("upper_hull", bmin[0], y_fender - 0.15, z)
            add_local_pt("upper_hull", bmax[0], y_fender - 0.15, z)

            # 3. High-poly circular arcs for Front Drive Sprocket & Rear Idler Wheel
            for a in range(8):
                ang = -math.pi * 0.5 + math.pi * a / 7.0
                add_local_pt("tracks", bmax[0] * 0.90 + 0.38 * math.cos(ang), (y_ground + 0.38) + 0.38 * math.sin(ang), z)
            for a in range(8):
                ang = math.pi * 0.5 + math.pi * a / 7.0
                add_local_pt("tracks", (bmin[0] + 0.20) + 0.35 * math.cos(ang), (y_ground + 0.35) + 0.35 * math.sin(ang), z)

            # Return track top & ground baseline
            add_local_pt("tracks", 0.0, y_fender + 0.05, z)
            add_local_pt("tracks", 0.0, y_ground, z)

        # 4. Turret Stowage Box / Rommelkiste (distinct tiered step behind turret)
        z_mid = (bmin[2] + bmax[2]) * 0.5
        add_local_pt("stowage_bin", x_t_rear, y_deck + 0.70, z_mid)
        add_local_pt("stowage_bin", x_t_rear - 0.35, y_deck + 0.65, z_mid)
        add_local_pt("stowage_bin", x_t_rear - 0.35, y_deck + 0.30, z_mid)
        add_local_pt("stowage_bin", x_t_rear, y_deck + 0.25, z_mid)

        # 5. Commander Cupola Dome (smooth multi-point circular arc)
        for a in range(8):
            ang = math.pi * a / 7.0
            cx = x_t_center + 0.22 * math.cos(ang)
            cy = (bmax[1] - 0.35) + 0.37 * math.sin(ang)
            add_local_pt("cupola", cx, cy, z_mid)
        add_local_pt("cupola", x_t_center, y_deck + 0.20, z_mid)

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
                    if any(bad in name for bad in BAD_SILHOUETTE_SUBSTRINGS):
                        continue
                    if any(bad in name for bad in INTERNAL_DM_SUBSTRINGS):
                        continue

                    lx, ly, lz = struct.unpack_from("<fff", raw_anim, i * 64 + 0x30)
                    if not math.isfinite(lx) or abs(lx) > 20.0 or abs(ly) > 12.0 or abs(lz) > 20.0:
                        continue

                    # 🛡️ Strictly clamp/filter points outside physical vehicle bounds (removes sky antennas & ground spikes)
                    if ly > max_allowed_y or ly < min_allowed_y:
                        continue

                    y_track_up = min(max_allowed_y, ly + 0.18)
                    y_track_dn = max(min_allowed_y, ly - 0.18)

                    is_cupola = "cupola" in name
                    is_turret_name = any(k in name for k in ("turret", "gun_mask", "cannon", "cls_gun", "breech")) and not any(k in name for k in ("hull", "body", "engine", "chassis", "track", "wheel", "fender", "glacis", "deck"))
                    in_turret_zone = (x_t_rear <= lx <= x_t_front + 0.15)

                    if is_cupola:
                        add_local_pt("cupola", lx, ly, lz)
                        add_local_pt("cupola", lx, min(max_allowed_y, ly + 0.18), lz)
                        add_local_pt("cupola", lx, y_deck + 0.20, lz)
                    elif (is_turret_name or in_turret_zone) and in_turret_zone and ly >= y_deck - 0.08:
                        # Turret is strictly bounded in X to preserve the step-down (deep line) to engine deck
                        add_local_pt("turret", lx, ly, lz)
                        add_local_pt("turret", lx, min(max_allowed_y, ly + 0.14), lz)
                        add_local_pt("turret", lx, y_deck - 0.08, lz)  # anchors bottom of turret into deck
                        if "mask" in name or "cannon" in name or "cls_gun" in name:
                            add_local_pt("turret", lx + 0.25, ly, lz)
                    elif "track" in name or "wheel" in name or "sprocket" in name or "drive" in name or "roller" in name:
                        add_local_pt("tracks", lx, ly, lz)
                        add_local_pt("tracks", lx, y_track_dn, lz)
                        add_local_pt("tracks", lx, y_track_up, lz)
                        # Multi-point circular roadwheel curvature
                        rw = 0.28
                        for a in (0, 1, 2, 3, 4, 5, 6, 7):
                            ang = a * 0.785398  # pi / 4
                            add_local_pt("tracks", lx + rw * math.cos(ang), max(min_allowed_y, ly + rw * math.sin(ang)), lz)
                    else:
                        # Hull & armor plates
                        add_local_pt("upper_hull", lx, ly, lz)
                        add_local_pt("upper_hull", lx, min(y_deck, ly + 0.12), lz)
                        add_local_pt("upper_hull", lx, y_fender - 0.08, lz)

    # Emergency fallback only if no DM bones could be loaded
    if not bones_loaded and bmin and bmax:
        y_split = bmin[1] + (bmax[1] - bmin[1]) * 0.45
        for x in (bmin[0], bmax[0]):
            for y in (bmin[1], y_split):
                for z in (bmin[2], bmax[2]):
                    add_local_pt("upper_hull", x, y, z)
        turret_w = (bmax[2] - bmin[2]) * 0.35
        for x in (x_t_rear, x_t_front):
            for y in (y_split, bmax[1]):
                for z in (-turret_w, turret_w):
                    add_local_pt("turret", x, y, z)

    # 7. Tapered Gun Barrel Tube & Dual-Baffle Muzzle Brake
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
                # Multi-segment tapered barrel steps (radius smoothly tapers towards muzzle)
                for step in (0.0, 0.15, 0.30, 0.50, 0.70, 0.85, 0.95):
                    r_tube = 0.095 - step * 0.040  # 9.5cm down to 5.5cm
                    bx = b_start[0] + dx * step
                    by = b_start[1] + dy * step
                    bz = b_start[2] + dz * step
                    for s in (-1.0, 1.0):
                        add_world_pt("barrel", bx + px * r_tube * s, by + r_tube * 0.5 * s, bz + pz * r_tube * s)
                        add_world_pt("barrel", bx + px * r_tube * s, by - r_tube * 0.5 * s, bz + pz * r_tube * s)

                # High-poly Dual-baffle Muzzle Brake
                rm = 0.15
                for s in (-1.0, 1.0):
                    add_world_pt("barrel", b_end[0] + px * rm * s, b_end[1] + rm * 0.65 * s, b_end[2] + pz * rm * s)
                    add_world_pt("barrel", b_end[0] + px * rm * s, b_end[1] - rm * 0.65 * s, b_end[2] + pz * rm * s)
                    add_world_pt("barrel", b_end[0] - dx * 0.06 + px * rm * s, b_end[1] + rm * 0.65 * s, b_end[2] - dz * 0.06 + pz * rm * s)
                    add_world_pt("barrel", b_end[0] - dx * 0.12 + px * (rm * 0.85) * s, b_end[1] + rm * 0.55 * s, b_end[2] - dz * 0.12 + pz * (rm * 0.85) * s)
        except Exception:
            pass

    # 8. Union active anatomical volumes into one watertight, continuous silhouette
    union_path = QPainterPath()
    for c_name in ("upper_hull", "driver_cab", "turret", "stowage_bin", "cupola", "barrel", "tracks"):
        pts = clusters.get(c_name, [])
        if len(pts) >= 3:
            poly = convex_hull_2d(pts)
            p = QPainterPath()
            p.addPolygon(QPolygonF([QPointF(x, y) for x, y in poly]))
            p.closeSubpath()
            union_path = union_path.united(p) if not union_path.isEmpty() else p

    if union_path.isEmpty():
        return None

    # 9. Extract ONLY the largest exterior contour to eliminate any internal lines or stray holes
    subpath_polys = union_path.toSubpathPolygons()
    if not subpath_polys:
        return None

    best_poly = max(subpath_polys, key=lambda poly: poly.boundingRect().width() * poly.boundingRect().height())
    clean_path = QPainterPath()
    clean_path.addPolygon(best_poly)
    clean_path.closeSubpath()

    # Viewport culling
    screen_rect = QRectF(0.0, 0.0, float(screen_w), float(screen_h))
    if not clean_path.boundingRect().intersects(screen_rect):
        return None

    return clean_path

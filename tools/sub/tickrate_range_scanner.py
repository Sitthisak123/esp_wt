#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tools/tickrate_range_scanner.py — Universal Auto-Search Tick Rate & Range Matrix Analyzer

เครื่องมือตรวจจับความถี่ (Tick Rate) ทุกช่วงระยะทาง (5 Range Steps)
และค้นหา Movement Pointer Offsets ทั้งหมดโดยอัตโนมัติ (Deep Auto-Search):
  1. กวาดสแกนหา Movement Pointers (0x0000 - 0x3200) บนเป้าหมายแบบอัตโนมัติ
  2. กวาดค้นหา Candidate Velocity / Kinematics Offsets ภายในแต่ละ Movement Struct
  3. คัดกรองเฉพาะ Offset ที่มีการเปลี่ยนแปลงจริงในฟิสิกส์ (Dynamic Motion Filtering)
  4. มอนิเตอร์วัด Tick Rate (Hz) แยกตาม 5 ช่วงระยะทาง (Distance Brackets):
       - Bracket 1: < 1,500m (ระยะประชิด / Dogfight)
       - Bracket 2: 1,500 - 2,500m (ระยะใกล้)
       - Bracket 3: 2,500 - 4,000m (ระยะกลาง / Radar BVR)
       - Bracket 4: 4,000 - 5,000m (ระยะไกล / Missile)
       - Bracket 5: > 5,000m (ระยะขอบฟ้า / Horizon LOD)
  5. แสดงผล Range Matrix สดแบบ Real-time Terminal Dashboard
  6. บันทึกผลลัพธ์เป็น JSON และ TXT ลงในโฟลเดอร์ dumps/ อัตโนมัติ
"""

import os
import sys
import time
import math
import struct
import select
import termios
import tty
import json
import argparse
from typing import Dict, List, Tuple, Any, Optional

def find_project_root():
    curr = os.path.abspath(os.path.dirname(__file__))
    while curr and curr != "/":
        if os.path.exists(os.path.join(curr, "src")):
            return curr
        curr = os.path.dirname(curr)
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

PROJECT_ROOT = find_project_root()
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.utils.scanner import (
    MemoryScanner, get_game_pid, get_game_base_address, init_dynamic_offsets
)
from src.utils.mul import (
    get_cgame_base, get_all_units, get_local_team,
    get_unit_pos, get_unit_status, is_valid_ptr,
    OFF_AIR_HIGH_TICK_MOVEMENT, OFF_AIR_HIGH_TICK_VEL,
    OFF_AIR_TARGET_HIGH_TICK_MOVEMENT, OFF_AIR_TARGET_HIGH_TICK_VEL,
    OFF_AIR_MOVEMENT, OFF_AIR_VEL, OFF_AIR_OMEGA,
    OFF_MY_AIR_MOVEMENT, OFF_MY_AIR_VEL
)

# =========================================================================
# 📍 นิยามช่วงระยะทางทั้ง 5 ช่วง (Distance Brackets)
# =========================================================================
RANGE_BRACKETS = [
    {
        "id": "1500m-",
        "short_name": "< 1500m",
        "name": "< 1,500m (ระยะประชิด)",
        "min_dist": 0.0,
        "max_dist": 1500.0,
        "color": "\033[96m",   # Cyan
        "desc": "Full Physics Rate (100%)",
    },
    {
        "id": "1500-2500m",
        "short_name": "1500-2500m",
        "name": "1,500 - 2,500m (ระยะใกล้)",
        "min_dist": 1500.0,
        "max_dist": 2500.0,
        "color": "\033[92m",   # Green
        "desc": "High Interpolation (~85%)",
    },
    {
        "id": "2500-4000m",
        "short_name": "2500-4000m",
        "name": "2,500 - 4,000m (ระยะกลาง)",
        "min_dist": 2500.0,
        "max_dist": 4000.0,
        "color": "\033[93m",   # Yellow
        "desc": "Dagor LOD Tier 1 (~67%)",
    },
    {
        "id": "4000-5000m",
        "short_name": "4000-5000m",
        "name": "4,000 - 5,000m (ระยะไกล)",
        "min_dist": 4000.0,
        "max_dist": 5000.0,
        "color": "\033[38;5;208m", # Orange
        "desc": "LOD Tier 2 Active (~44%)",
    },
    {
        "id": "5000m+",
        "short_name": "> 5000m",
        "name": "> 5,000m (ระยะขอบฟ้า)",
        "min_dist": 500.0,     # will be overridden by check dist >= 5000.0
        "max_dist": 999999.0,
        "color": "\033[91m",   # Red
        "desc": "Horizon Base Tick (~18%)",
    },
]

def get_bracket_idx(dist: float) -> int:
    """แปลงระยะทางเป็น Index ของ Range Bracket (0..4)"""
    if dist < 1500.0:
        return 0
    elif dist < 2500.0:
        return 1
    elif dist < 4000.0:
        return 2
    elif dist < 5000.0:
        return 3
    else:
        return 4


# =========================================================================
# 🔍 โครงสร้างเก็บข้อมูล Candidate Channel
# =========================================================================
class ChannelCandidate:
    def __init__(self, p_off: int, v_off: int, data_type: str, label: str = ""):
        self.p_off = p_off              # Offset บน u_ptr (e.g. 0x24C0)
        self.v_off = v_off              # Offset ภายใน Move Struct (e.g. 0x0E90)
        self.data_type = data_type      # "FLOAT_VEC3", "SCALAR_FLOAT", "DOUBLE_VEC3", "ROT_MAT3X3"
        self.label = label or f"0x{p_off:04X}_0x{v_off:04X}"
        self.key = f"0x{p_off:04X}_0x{v_off:04X}_{data_type}"

        # สถานะการอ่านสดแยกรายเป้าหมาย (ป้องกันข้ามเป้าหมายแล้ว diff หลอก)
        self.target_last_val: Dict[int, Any] = {}
        self.target_last_time: Dict[int, float] = {}
        self.last_speed_kmh: float = 0.0

        # ข้อมูลสะสมแยกตาม 5 Brackets: { bracket_idx: { "ticks": int, "samples": int, "window_sec": float, "hz": float, "spd_sum": float } }
        self.bracket_stats = {
            i: {"ticks": 0, "samples": 0, "window_sec": 0.0, "hz": 0.0, "spd_sum": 0.0}
            for i in range(len(RANGE_BRACKETS))
        }

        # ประเมิน LOD Stability
        self.overall_max_hz = 0.0
        self.overall_avg_hz = 0.0
        self.stability_tag = "รอวิเคราะห์"

    def update_sample(self, raw_bytes: bytes, u_ptr: int, bracket_idx: int, curr_t: float, threshold: float = 0.005) -> bool:
        """ประมวลผล 1 Sample ใน Bracket ปัจจุบัน โดยเทียบกับ Target นั้นๆ โดยเฉพาะ"""
        if not raw_bytes:
            return False

        stats = self.bracket_stats[bracket_idx]
        stats["samples"] += 1

        prev_t = self.target_last_time.get(u_ptr)
        if prev_t is not None:
            dt = curr_t - prev_t
            if 0.0005 < dt < 1.0:
                stats["window_sec"] += dt
        self.target_last_time[u_ptr] = curr_t

        is_tick = False
        parsed_val = None
        speed_kmh = 0.0

        try:
            if self.data_type == "FLOAT_VEC3":
                if len(raw_bytes) >= 12:
                    v = struct.unpack_from("<fff", raw_bytes)
                    if all(math.isfinite(x) for x in v):
                        parsed_val = v
                        spd_ms = math.sqrt(v[0]**2 + v[1]**2 + v[2]**2)
                        speed_kmh = spd_ms * 3.6
                        last_v = self.target_last_val.get(u_ptr)
                        if last_v is not None:
                            diff = math.sqrt(sum((v[i] - last_v[i])**2 for i in range(3)))
                            if diff > threshold:
                                is_tick = True
            elif self.data_type == "SCALAR_FLOAT":
                if len(raw_bytes) >= 4:
                    val = struct.unpack_from("<f", raw_bytes)[0]
                    if math.isfinite(val):
                        parsed_val = val
                        speed_kmh = abs(val) * 3.6
                        last_v = self.target_last_val.get(u_ptr)
                        if last_v is not None and abs(val - last_v) > threshold:
                            is_tick = True
            elif self.data_type == "DOUBLE_VEC3":
                if len(raw_bytes) >= 24:
                    v = struct.unpack_from("<ddd", raw_bytes)
                    if all(math.isfinite(x) for x in v):
                        parsed_val = v
                        spd_ms = math.sqrt(v[0]**2 + v[1]**2 + v[2]**2)
                        speed_kmh = spd_ms * 3.6
                        last_v = self.target_last_val.get(u_ptr)
                        if last_v is not None:
                            diff = math.sqrt(sum((v[i] - last_v[i])**2 for i in range(3)))
                            if diff > threshold:
                                is_tick = True
            elif self.data_type == "ROT_MAT3X3":
                if len(raw_bytes) >= 36:
                    m = struct.unpack_from("<9f", raw_bytes)
                    if all(math.isfinite(x) for x in m):
                        parsed_val = m
                        last_v = self.target_last_val.get(u_ptr)
                        if last_v is not None:
                            diff = max(abs(m[i] - last_v[i]) for i in range(9))
                            if diff > 0.001:
                                is_tick = True
        except Exception:
            return False

        if parsed_val is not None:
            self.target_last_val[u_ptr] = parsed_val
            self.last_speed_kmh = speed_kmh
            stats["spd_sum"] += speed_kmh

            if is_tick:
                stats["ticks"] += 1

            if stats["window_sec"] > 0.1:
                stats["hz"] = stats["ticks"] / stats["window_sec"]

        return is_tick

    def compute_summary(self):
        """คำนวณสรุปความเสถียร LOD และบทบาทที่แนะนำ"""
        measured_hzs = [
            self.bracket_stats[i]["hz"]
            for i in range(len(RANGE_BRACKETS))
            if self.bracket_stats[i]["samples"] >= 10
        ]
        if not measured_hzs:
            self.stability_tag = "⚪ ข้อมูลไม่พอ"
            return

        self.overall_max_hz = max(measured_hzs)
        self.overall_avg_hz = sum(measured_hzs) / len(measured_hzs)

        close_hz = self.bracket_stats[0]["hz"] if self.bracket_stats[0]["samples"] >= 10 else self.overall_max_hz
        far_hz = self.bracket_stats[4]["hz"] if self.bracket_stats[4]["samples"] >= 10 else 0.0

        if close_hz >= 38.0:
            if far_hz >= 30.0:
                self.stability_tag = "👑 เสถียรสูงสุด (Physics ไม่ลดทอน)"
            elif far_hz >= 15.0:
                self.stability_tag = "⭐ ดีเยี่ยม (LOD ปกติ)"
            else:
                self.stability_tag = "🟢 ดีมาก (LOD ระยะไกล)"
        elif close_hz >= 20.0:
            self.stability_tag = "🟡 ปานกลาง (Interpolated)"
        elif close_hz >= 8.0:
            self.stability_tag = "🟠 ความถี่ต่ำ (Throttled)"
        else:
            self.stability_tag = "🔴 ต่ำมาก / กระตุก"


# =========================================================================
# ⚙️ Auto-Search Scanner Engine
# =========================================================================
class AutoSearchTickrateEngine:
    def __init__(self, scanner: MemoryScanner, base_addr: int, cgame: int):
        self.scanner = scanner
        self.base_addr = base_addr
        self.cgame = cgame
        self.channels: Dict[str, ChannelCandidate] = {}
        self.pointer_cache: Dict[Tuple[int, int], int] = {} # (u_ptr, p_off) -> move_ptr
        self.target_units: List[Dict[str, Any]] = []
        self.start_time = time.time()
        self.last_rescan_time = 0.0

    def discover_channels_from_unit(self, u_ptr: int, gt_spd_kmh: float = 0.0) -> List[ChannelCandidate]:
        """กวาดสแกนหา Movement Offsets และ Candidate Velocity ทั้งหมดบน Unit Struct"""
        new_candidates = []

        # 1. เพิ่ม Baseline Known Channels ที่ได้รับการยืนยันแล้ว
        known_specs = [
            (0x24C0, 0x0E90, "SCALAR_FLOAT", "0x24C0 -> 0x0E90 (AirSpeed Float)"),
            (0x24C0, 0x22D0, "FLOAT_VEC3",   "0x24C0 -> 0x22D0 (3D Velocity Vec)"),
            (0x24C0, 0x17D8, "FLOAT_VEC3",   "0x24C0 -> 0x17D8 (Alt 3D World Vec)"),
            (0x24C0, 0x1D08, "FLOAT_VEC3",   "0x24C0 -> 0x1D08 (Alt 3D Vec)"),
            (0x20F0, 0x07C0, "FLOAT_VEC3",   "0x20F0 -> 0x07C0 (Target High-Tick)"),
            (0x20F0, 0x0CF0, "FLOAT_VEC3",   "0x20F0 -> 0x0CF0 (Target Alt Vec)"),
            (0x0000, 0x0D14, "ROT_MAT3X3",   "0x0000 -> 0x0D14 (Kinematic Rot Mat)"),
            (0x14B8, 0x0F48, "FLOAT_VEC3",   "0x14B8 -> 0x0F48 (Target Alt 2)"),
            (0x0018, 0x0318, "FLOAT_VEC3",   "0x0018 -> 0x0318 (Legacy Net Move)"),
            (0x0018, 0x0550, "FLOAT_VEC3",   "0x0018 -> 0x0550 (Net Raw Omega)"),
        ]

        for p_off, v_off, dtype, lbl in known_specs:
            cand = ChannelCandidate(p_off, v_off, dtype, lbl)
            new_candidates.append(cand)

        # 2. Deep Memory Auto-Search: กวาดหา Pointer ทั้งหมดบน u_ptr (0x0000 - 0x3200)
        u_data = self.scanner.read_mem(u_ptr, 0x3200)
        if not u_data:
            return new_candidates

        valid_ptrs = []
        for p_off in range(0, len(u_data) - 8, 8):
            p_val = struct.unpack_from("<Q", u_data, p_off)[0]
            if is_valid_ptr(p_val) and p_val != u_ptr:
                valid_ptrs.append((p_off, p_val))

        min_spd_ms = 5.0
        max_spd_ms = 1500.0
        expected_ms = gt_spd_kmh / 3.6 if gt_spd_kmh > 20.0 else None

        # 3. เจาะสำรวจหน่วยความจำในแต่ละ Movement Struct (0x0000 - 0x2200)
        for p_off, p_val in valid_ptrs:
            mem = self.scanner.read_mem(p_val, 0x2200)
            if not mem:
                continue

            # 3.1 สแกนหา Float Vec3
            for v_off in range(0, len(mem) - 12, 4):
                try:
                    vx, vy, vz = struct.unpack_from("<fff", mem, v_off)
                    if all(math.isfinite(x) for x in (vx, vy, vz)):
                        spd = math.sqrt(vx**2 + vy**2 + vz**2)
                        if min_spd_ms <= spd <= max_spd_ms:
                            # ถ้ามีความเร็ว Ground Truth ให้ตรวจว่าขนาดใกล้เคียงหรือไม่
                            if expected_ms is None or abs(spd - expected_ms) <= max(15.0, expected_ms * 0.45):
                                lbl = f"0x{p_off:04X} -> 0x{v_off:04X} (Auto Vec3)"
                                cand = ChannelCandidate(p_off, v_off, "FLOAT_VEC3", lbl)
                                new_candidates.append(cand)
                except Exception:
                    pass

            # 3.2 สแกนหา Scalar Float Speed (ตรงกับความเร็วปัจจุบัน)
            if expected_ms and expected_ms > 10.0:
                for v_off in range(0, len(mem) - 4, 4):
                    try:
                        val = struct.unpack_from("<f", mem, v_off)[0]
                        if math.isfinite(val) and abs(val - expected_ms) <= max(5.0, expected_ms * 0.15):
                            lbl = f"0x{p_off:04X} -> 0x{v_off:04X} (Auto Speed Float)"
                            cand = ChannelCandidate(p_off, v_off, "SCALAR_FLOAT", lbl)
                            new_candidates.append(cand)
                    except Exception:
                        pass

        return new_candidates

    def run_dynamic_filter(self, u_ptr: int, candidates: List[ChannelCandidate], sample_duration: float = 1.0) -> List[ChannelCandidate]:
        """ทดสอบอ่านสด 1 วินาทีเพื่อคัดกรองเฉพาะ Offset ที่มีการเปลี่ยนแปลงจริง (Ticks > 0)"""
        p_vals = {}
        for c in candidates:
            if c.p_off == 0x0:
                p_vals[c.p_off] = u_ptr
            elif c.p_off not in p_vals:
                raw_p = self.scanner.read_mem(u_ptr + c.p_off, 8)
                p_vals[c.p_off] = struct.unpack("<Q", raw_p)[0] if (raw_p and len(raw_p) == 8) else 0

        # Snapshot ค่าเริ่มต้น
        initial_reads = {}
        for c in candidates:
            m_ptr = p_vals.get(c.p_off, 0)
            if is_valid_ptr(m_ptr):
                sz = 24 if "DOUBLE" in c.data_type else (36 if "ROT" in c.data_type else (4 if "SCALAR" in c.data_type else 12))
                raw = self.scanner.read_mem(m_ptr + c.v_off, sz)
                if raw and len(raw) == sz:
                    initial_reads[c.key] = raw

        ticks_count = {c.key: 0 for c in candidates}
        last_reads = dict(initial_reads)

        t_end = time.time() + sample_duration
        while time.time() < t_end:
            for c in candidates:
                m_ptr = p_vals.get(c.p_off, 0)
                if not is_valid_ptr(m_ptr):
                    continue
                sz = 24 if "DOUBLE" in c.data_type else (36 if "ROT" in c.data_type else (4 if "SCALAR" in c.data_type else 12))
                raw = self.scanner.read_mem(m_ptr + c.v_off, sz)
                if raw and raw != last_reads.get(c.key):
                    ticks_count[c.key] += 1
                    last_reads[c.key] = raw
            time.sleep(0.005)

        # เก็บเฉพาะ Offset ที่มี Ticks >= 1
        dynamic_cands = []
        seen_keys = set()
        for c in candidates:
            if c.key in seen_keys:
                continue
            ticks = ticks_count.get(c.key, 0)
            # รักษา Known Offsets สำคัญไว้เสมอ แม้รอบทดสอบจะ Ticks ต่ำ
            is_essential = (c.p_off in (0x24C0, 0x20F0, 0x0D14, 0x0018))
            if ticks >= 2 or is_essential:
                seen_keys.add(c.key)
                dynamic_cands.append(c)

        return dynamic_cands

    def refresh_targets(self) -> List[Dict[str, Any]]:
        """ค้นหาเป้าหมายทางอากาศทุกลำและคำนวณระยะทางกับ Ground Truth Speed"""
        my_unit, _ = get_local_team(self.scanner, self.base_addr)
        my_pos = get_unit_pos(self.scanner, my_unit) if my_unit else None

        all_units = get_all_units(self.scanner, self.cgame)
        targets = []

        now = time.time()
        for u_ptr, is_air in all_units:
            if u_ptr == my_unit or not is_air:
                continue

            st = get_unit_status(self.scanner, u_ptr, read_name=True)
            name = st[2] if (st and len(st) >= 3 and st[2]) else "AIR"
            state = st[1] if (st and len(st) >= 2) else 0

            # ข้ามยูนิตที่ตกหรือตายแล้ว
            if state >= 2:
                continue

            pos = get_unit_pos(self.scanner, u_ptr)
            if not pos or all(abs(p) < 0.1 for p in pos):
                continue

            dist = math.dist(my_pos, pos) if (my_pos and pos) else 9999.0
            b_idx = get_bracket_idx(dist)

            targets.append({
                "ptr": u_ptr,
                "name": name,
                "dist": dist,
                "pos": pos,
                "bracket_idx": b_idx,
                "bracket_name": RANGE_BRACKETS[b_idx]["short_name"],
                "bracket_color": RANGE_BRACKETS[b_idx]["color"],
                "gt_speed_kmh": 0.0,
            })

        targets.sort(key=lambda x: x["dist"])
        self.target_units = targets
        return targets

    def measure_ground_truth(self, target: Dict[str, Any], sample_sec: float = 0.25) -> float:
        """วัดความเร็ว Ground Truth จริงของเป้าหมายจาก Delta Pos / Delta t"""
        u_ptr = target["ptr"]
        p1 = get_unit_pos(self.scanner, u_ptr)
        t1 = time.time()
        time.sleep(sample_sec)
        p2 = get_unit_pos(self.scanner, u_ptr)
        t2 = time.time()

        if not p1 or not p2:
            return 0.0

        dt = max(t2 - t1, 1e-4)
        vx = (p2[0] - p1[0]) / dt
        vy = (p2[1] - p1[1]) / dt
        vz = (p2[2] - p1[2]) / dt
        spd_kmh = math.sqrt(vx*vx + vy*vy + vz*vz) * 3.6
        target["gt_speed_kmh"] = spd_kmh
        return spd_kmh


# =========================================================================
# 📊 UI & Terminal Dashboard Renderer
# =========================================================================
def format_hz_cell(hz: float, samples: int) -> str:
    """จัดรูปแบบตัวเลข Hz พร้อมสีสถานะความถี่"""
    if samples < 5:
        return "\033[90m    -    \033[0m"
    if hz >= 38.0:
        return f"\033[92m{hz:5.1f} Hz\033[0m" # High (Green)
    elif hz >= 20.0:
        return f"\033[93m{hz:5.1f} Hz\033[0m" # Medium (Yellow)
    elif hz >= 8.0:
        return f"\033[38;5;208m{hz:5.1f} Hz\033[0m" # Low (Orange)
    else:
        return f"\033[91m{hz:5.1f} Hz\033[0m" # Throttled / Dead (Red)


def render_dashboard(engine: AutoSearchTickrateEngine, elapsed_sec: float):
    """เรนเดอร์หน้า Dashboard ผลการวิเคราะห์ Range Matrix แบบสด"""
    # ย้อน Cursor ไปบนสุดและล้างจอ (\033[H\033[J)
    sys.stdout.write("\033[H\033[J")

    print("\033[1;36m" + "═" * 108 + "\033[0m")
    print(f"\033[1;37m🚀 [WT TICK RATE RANGE SCANNER] — Auto-Search Multi-Bracket Kinematics Analyzer\033[0m")
    print(f"⏱️ เวลาที่วิเคราะห์: \033[93m{elapsed_sec:.1f}s\033[0m | เป้าหมายที่กำลังบิน: \033[92m{len(engine.target_units)} ลำ\033[0m | Candidates ที่ตรวจพบ: \033[96m{len(engine.channels)}\033[0m")
    print("\033[1;36m" + "─" * 108 + "\033[0m")

    # 1. รายชื่อเป้าหมายและ Range Bracket ที่ครอบคลุมอยู่
    print("\033[1;33m📍 สถานะเป้าหมายที่ตรวจจับได้และช่วงระยะทาง (Active Target Radar):\033[0m")
    if engine.target_units:
        for t in engine.target_units[:4]:
            b_col = t['bracket_color']
            b_name = t['bracket_name']
            gt_spd = t.get('gt_speed_kmh', 0.0)
            spd_str = f"{gt_spd:.1f} km/h" if gt_spd > 0 else "กำลังวัด..."
            print(f"  ✈️ \033[1;37m{t['name']:14s}\033[0m | ระยะห่าง: \033[96m{t['dist']:6.0f}m\033[0m | ช่วง: {b_col}[{b_name:^11s}]\033[0m | Ground Truth: \033[92m{spd_str}\033[0m")
    else:
        print("  \033[90m(ยังไม่พบเป้าหมายเครื่องบินในฉาก กรุณาเข้าโหมด Test Drive หรือรอเป้าหมายเกิด)\033[0m")

    print("\033[1;36m" + "─" * 108 + "\033[0m")

    # 2. ตาราง Range Matrix
    # คอลัมน์: Move -> Vel | Type | <1500m | 1500-2500m | 2500-4000m | 4000-5000m | >5000m | Stability LOD
    headers = [
        "Movement Offset", "Data Type", "< 1500m", "1500-2500m", "2500-4000m", "4000-5000m", "> 5000m", "ความเสถียร LOD / บทบาท"
    ]
    print(f"\033[1;37m{headers[0]:<22s} {headers[1]:<12s} {headers[2]:^9s} {headers[3]:^11s} {headers[4]:^11s} {headers[5]:^11s} {headers[6]:^9s}  {headers[7]:<22s}\033[0m")
    print("─" * 108)

    # จัดเรียง candidates: นำ 0x24C0, 0x20F0 ขึ้นก่อน ตามด้วย max_hz
    sorted_cands = sorted(
        engine.channels.values(),
        key=lambda c: (
            -1000 if c.p_off == 0x24C0 else (-500 if c.p_off == 0x20F0 else (-200 if c.p_off == 0x0D14 else -c.overall_max_hz))
        )
    )

    for c in sorted_cands[:22]: # แสดง 22 อันดับแรก
        c.compute_summary()
        m_str = f"0x{c.p_off:04X} -> 0x{c.v_off:04X}"
        if c.p_off == 0x24C0:
            m_col = "\033[1;96m" # Highlight Primary 0x24C0
        elif c.p_off == 0x20F0:
            m_col = "\033[1;93m" # Highlight 0x20F0
        elif c.p_off == 0x0018:
            m_col = "\033[90m"   # Gray for legacy
        else:
            m_col = "\033[37m"

        type_str = c.data_type.replace("_VEC3", "").replace("_FLOAT", "").replace("_MAT3X3", "")
        
        c0 = format_hz_cell(c.bracket_stats[0]["hz"], c.bracket_stats[0]["samples"])
        c1 = format_hz_cell(c.bracket_stats[1]["hz"], c.bracket_stats[1]["samples"])
        c2 = format_hz_cell(c.bracket_stats[2]["hz"], c.bracket_stats[2]["samples"])
        c3 = format_hz_cell(c.bracket_stats[3]["hz"], c.bracket_stats[3]["samples"])
        c4 = format_hz_cell(c.bracket_stats[4]["hz"], c.bracket_stats[4]["samples"])

        stab = c.stability_tag
        print(f"{m_col}{m_str:<22s}\033[0m {type_str:<12s} {c0} {c1} {c2} {c3} {c4}  {stab}")

    print("─" * 108)
    print("\033[90mคำสั่ง: [S] สแกนหา Offsets ใหม่ | [C] ล้างค่าสถิติ Matrix | [D] บันทึกผลลง JSON/TXT | [Q] ออกจากโปรแกรม\033[0m")
    sys.stdout.flush()


# =========================================================================
# 💾 Export & Persistence Functions
# =========================================================================
def save_reports(engine: AutoSearchTickrateEngine, output_json: Optional[str] = None) -> Tuple[str, str]:
    """บันทึกข้อมูล Range Matrix ลงใน JSON และ Text Report"""
    dumps_dir = os.path.join(PROJECT_ROOT, "dumps")
    os.makedirs(dumps_dir, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")

    json_path = output_json or os.path.join(dumps_dir, f"tickrate_range_matrix_{ts}.json")
    txt_path = os.path.join(dumps_dir, f"tickrate_range_matrix_{ts}.txt")

    # เตรียม Data สำหรับ JSON
    data = {
        "recorded_at": time.time(),
        "timestamp_str": time.strftime("%Y-%m-%d %H:%M:%S"),
        "brackets_def": RANGE_BRACKETS,
        "targets": [
            {"ptr": hex(t["ptr"]), "name": t["name"], "dist": t["dist"], "gt_speed_kmh": t.get("gt_speed_kmh", 0.0)}
            for t in engine.target_units
        ],
        "channels": {}
    }

    for key, c in engine.channels.items():
        c.compute_summary()
        data["channels"][key] = {
            "move_off": hex(c.p_off),
            "vel_off": hex(c.v_off),
            "data_type": c.data_type,
            "label": c.label,
            "max_hz": round(c.overall_max_hz, 1),
            "avg_hz": round(c.overall_avg_hz, 1),
            "stability_tag": c.stability_tag,
            "ranges": {
                RANGE_BRACKETS[i]["short_name"]: {
                    "hz": round(c.bracket_stats[i]["hz"], 1),
                    "samples": c.bracket_stats[i]["samples"],
                    "ticks": c.bracket_stats[i]["ticks"],
                    "window_sec": round(c.bracket_stats[i]["window_sec"], 2),
                }
                for i in range(len(RANGE_BRACKETS))
            }
        }

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    # บันทึก Text Report
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write("=" * 90 + "\n")
        f.write(f"WT TICK RATE RANGE MATRIX REPORT — {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write("=" * 90 + "\n\n")
        f.write(f"Targets ({len(engine.target_units)}):\n")
        for t in engine.target_units:
            f.write(f"  - {t['name']:15s} ptr={hex(t['ptr'])} dist={t['dist']:.0f}m gt_spd={t.get('gt_speed_kmh', 0.0):.1f}km/h\n")
        f.write("\n" + "-" * 90 + "\n")
        f.write(f"{'Movement Offset':<20s} {'Type':<12s} {'<1500m':^10s} {'1500-2500m':^12s} {'2500-4000m':^12s} {'4000-5000m':^12s} {'>5000m':^10s} {'Verdict'}\n")
        f.write("-" * 90 + "\n")
        for key, c in sorted(engine.channels.items(), key=lambda x: -x[1].overall_max_hz):
            m_str = f"0x{c.p_off:04X}->0x{c.v_off:04X}"
            c0 = f"{c.bracket_stats[0]['hz']:.1f}Hz" if c.bracket_stats[0]['samples'] >= 5 else "-"
            c1 = f"{c.bracket_stats[1]['hz']:.1f}Hz" if c.bracket_stats[1]['samples'] >= 5 else "-"
            c2 = f"{c.bracket_stats[2]['hz']:.1f}Hz" if c.bracket_stats[2]['samples'] >= 5 else "-"
            c3 = f"{c.bracket_stats[3]['hz']:.1f}Hz" if c.bracket_stats[3]['samples'] >= 5 else "-"
            c4 = f"{c.bracket_stats[4]['hz']:.1f}Hz" if c.bracket_stats[4]['samples'] >= 5 else "-"
            f.write(f"{m_str:<20s} {c.data_type:<12s} {c0:^10s} {c1:^12s} {c2:^12s} {c3:^12s} {c4:^10s} {c.stability_tag}\n")
        f.write("=" * 90 + "\n")

    return json_path, txt_path


# =========================================================================
# 🎮 Non-blocking Keyboard Input Helper
# =========================================================================
def check_key_pressed() -> Optional[str]:
    """ตรวจสอบการกดคีย์บอร์ดแบบ non-blocking บน Linux terminal"""
    if not sys.stdin.isatty():
        return None
    rlist, _, _ = select.select([sys.stdin], [], [], 0)
    if rlist:
        try:
            return sys.stdin.read(1)
        except Exception:
            return None
    return None


# =========================================================================
# 🚀 Main Runner
# =========================================================================
def main():
    parser = argparse.ArgumentParser(description="Auto-Search Tick Rate & Range Matrix Analyzer")
    parser.add_argument("--duration", type=float, default=0.0, help="ระยะเวลาทำงาน (วินาที, 0 = รันต่อเนื่องจนกด Q)")
    parser.add_argument("--threshold", type=float, default=0.005, help="เกณฑ์ความต่างเวกเตอร์ขั้นต่ำที่นับเป็น 1 Tick")
    parser.add_argument("--json", type=str, default=None, help="ระบุตำแหน่งไฟล์ JSON output")
    args = parser.parse_args()

    pid = get_game_pid()
    if not pid:
        print("❌ ไม่พบ PID ของเกม War Thunder ('aces') กรุณาเปิดเกมก่อนรันโปรแกรม")
        sys.exit(1)

    base_addr = get_game_base_address(pid)
    if base_addr == 0:
        print(f"❌ พบ PID {pid} แต่ไม่พบ base address ของ aces")
        sys.exit(1)

    scanner = MemoryScanner(pid)
    init_dynamic_offsets(scanner, base_addr)
    cgame = get_cgame_base(scanner, base_addr)

    if not cgame:
        print("❌ ไม่พบ CGame Base Address (DAT_MANAGER)")
        sys.exit(1)

    engine = AutoSearchTickrateEngine(scanner, base_addr, cgame)
    print("🔍 กำลังค้นหาเป้าหมายเครื่องบินในฉาก...")
    targets = engine.refresh_targets()
    print(f"✈️ ตรวจพบเครื่องบินทั้งหมด: {len(targets)} ลำ")

    # กวาดหา Candidates เริ่มต้นจากเป้าหมายทุกลำ
    print("🚀 กำลังรัน Deep Auto-Search ค้นหา Movement Pointers & Candidate Offsets...")
    for t in targets[:3]:
        engine.measure_ground_truth(t, sample_sec=0.2)
        discovered = engine.discover_channels_from_unit(t["ptr"], t.get("gt_speed_kmh", 0.0))
        filtered = engine.run_dynamic_filter(t["ptr"], discovered, sample_duration=0.8)
        for c in filtered:
            if c.key not in engine.channels:
                engine.channels[c.key] = c

    print(f"✅ คัดกรองเสร็จสิ้น! พบ Active Dynamic Channels ทั้งหมด: {len(engine.channels)} รายการ")
    time.sleep(1.0)

    # เตรียม Terminal สำหรับ Real-time dashboard
    old_term_settings = None
    if sys.stdin.isatty():
        old_term_settings = termios.tcgetattr(sys.stdin)
        tty.setcbreak(sys.stdin.fileno())

    start_t = time.time()
    last_render_t = 0.0
    last_target_refresh_t = 0.0

    try:
        while True:
            curr_t = time.time()
            elapsed = curr_t - start_t

            if args.duration > 0 and elapsed >= args.duration:
                break

            # 1. รีเฟรชตำแหน่งเป้าหมายและ Range Bracket ทุก 0.5 วินาที
            if curr_t - last_target_refresh_t >= 0.5:
                engine.refresh_targets()
                last_target_refresh_t = curr_t

            # 2. เก็บตัวอย่าง Tick Rate จากเป้าหมายทุกตัวที่บินอยู่
            if engine.target_units and engine.channels:
                # วนลูปอ่านข้อมูลของเป้าหมายแต่ละตัว
                for t in engine.target_units:
                    u_ptr = t["ptr"]
                    b_idx = t["bracket_idx"]
                    dt_sample = 0.005 # ความละเอียดการวัด 5ms (สูงสุด ~200Hz)

                    # อ่าน Movement Pointers Cache
                    for c in engine.channels.values():
                        cache_key = (u_ptr, c.p_off)
                        m_ptr = engine.pointer_cache.get(cache_key)
                        if m_ptr is None:
                            if c.p_off == 0x0:
                                m_ptr = u_ptr
                            else:
                                raw_p = scanner.read_mem(u_ptr + c.p_off, 8)
                                m_ptr = struct.unpack("<Q", raw_p)[0] if (raw_p and len(raw_p) == 8) else 0
                            engine.pointer_cache[cache_key] = m_ptr

                        if not is_valid_ptr(m_ptr):
                            continue

                        sz = 24 if "DOUBLE" in c.data_type else (36 if "ROT" in c.data_type else (4 if "SCALAR" in c.data_type else 12))
                        raw = scanner.read_mem(m_ptr + c.v_off, sz)
                        if raw and len(raw) == sz:
                            c.update_sample(raw, u_ptr, b_idx, curr_t=curr_t, threshold=args.threshold)

            # 3. เรนเดอร์ Dashboard ทุกๆ 0.2 วินาที (5 FPS Display Update)
            if curr_t - last_render_t >= 0.2:
                render_dashboard(engine, elapsed)
                last_render_t = curr_t

            # 4. ตรวจสอบคีย์ลัดจากผู้ใช้
            key = check_key_pressed()
            if key:
                key_lower = key.lower()
                if key_lower == 'q':
                    break
                elif key_lower == 'c':
                    # ล้างค่าสถิติ
                    for c in engine.channels.values():
                        c.bracket_stats = {
                            i: {"ticks": 0, "samples": 0, "window_sec": 0.0, "hz": 0.0, "spd_sum": 0.0}
                            for i in range(len(RANGE_BRACKETS))
                        }
                elif key_lower == 's':
                    # ทำการ Auto-Search ใหม่อีกครั้ง
                    print("\n🔄 กำลังรัน Auto-Search ใหม่...")
                    engine.pointer_cache.clear()
                    targets = engine.refresh_targets()
                    for t in targets[:2]:
                        discovered = engine.discover_channels_from_unit(t["ptr"], t.get("gt_speed_kmh", 0.0))
                        filtered = engine.run_dynamic_filter(t["ptr"], discovered, sample_duration=0.5)
                        for c in filtered:
                            if c.key not in engine.channels:
                                engine.channels[c.key] = c
                elif key_lower == 'd':
                    j_path, t_path = save_reports(engine, args.json)
                    print(f"\n💾 บันทึกรายงานแล้ว: {j_path}")
                    time.sleep(1.0)

            time.sleep(0.005)

    finally:
        if old_term_settings and sys.stdin.isatty():
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, old_term_settings)

    print("\n" + "=" * 80)
    print("💾 กำลังบันทึกผลการวิเคราะห์ Tick Rate Range Matrix ขั้นสุดท้าย...")
    j_path, t_path = save_reports(engine, args.json)
    print(f"✅ บันทึก JSON สำเร็จ: \033[92m{j_path}\033[0m")
    print(f"✅ บันทึก TXT สำเร็จ : \033[92m{t_path}\033[0m")
    print("=" * 80)


if __name__ == "__main__":
    main()

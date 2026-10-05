#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
tools/move_buffer_deep_analyzer.py — Move Struct & Client Interpolation Buffer Deep Analyzer

เครื่องมือดัมพ์และวิเคราะห์โครงสร้างหน่วยความจำเชิงลึกระดับเฟรมต่อเฟรม:
  1. วิเคราะห์บล็อกหลัก: Move 0x24C0 ช่วง Client Interpolation Buffer (0x0180 - 0x02A0)
  2. วิเคราะห์บล็อกอ้างอิง: Move 0x24C0 ช่วง Airspeed / Vector (0x0E80 - 0x0EA8, 0x17D0, 0x22C0)
  3. เปรียบเทียบกับ Move ทางเลือก: Move 0x14B8 (0x0F40 - 0x0F60)
  4. คำนวณ Ground Truth Speed & Vector สดจาก Delta Pos ของตัวเกม
  5. เปรียบเทียบ Correlation:
     - ตรวจสอบความสอดคล้องของขนาดความเร็ว (Speed Error %)
     - ตรวจสอบทิศทางการเคลื่อนที่ (Cosine Similarity กับ Ground Truth)
     - คำนวณ Finite Difference (ΔPos/Δt) ของทุกตำแหน่งพิกัดในบัฟเฟอร์
  6. จัดอันดับ Candidate ที่มี Tick Rate สูง (25-35 Hz) และค่าทางฟิสิกส์ถูกต้องที่สุด
  7. แสดงผล Real-time Terminal Dashboard และบันทึกรายงานลง dumps/ อัตโนมัติ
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
    get_unit_pos, get_unit_status, is_valid_ptr
)

# =========================================================================
# ⚙️ Helper Functions & Math
# =========================================================================
def vec3_mag(v: Tuple[float, float, float]) -> float:
    return math.sqrt(v[0]*v[0] + v[1]*v[1] + v[2]*v[2])

def vec3_cos_sim(v1: Tuple[float, float, float], v2: Tuple[float, float, float]) -> float:
    m1 = vec3_mag(v1)
    m2 = vec3_mag(v2)
    if m1 < 1e-4 or m2 < 1e-4:
        return 0.0
    dot = v1[0]*v2[0] + v1[1]*v2[1] + v1[2]*v2[2]
    sim = dot / (m1 * m2)
    return max(-1.0, min(1.0, sim))

def check_key_pressed():
    if not sys.stdin.isatty():
        return None
    dr, _, _ = select.select([sys.stdin], [], [], 0)
    if dr:
        return sys.stdin.read(1)
    return None


# =========================================================================
# 📊 Structure: Candidate Offset Tracker
# =========================================================================
class OffsetFieldTracker:
    def __init__(self, move_off: int, field_off: int, data_type: str, label: str):
        self.move_off = move_off
        self.field_off = field_off
        self.data_type = data_type # "FLOAT", "VEC3"
        self.label = label
        self.key = f"0x{move_off:04X}_0x{field_off:04X}_{data_type}"

        self.last_raw: Optional[bytes] = None
        self.last_val: Any = None
        self.last_update_t: float = 0.0
        self.ticks: int = 0
        self.samples: int = 0
        self.hz: float = 0.0
        self.window_sec: float = 0.0

        # Correlation Metrics
        self.current_mag: float = 0.0
        self.current_speed_kmh: float = 0.0
        self.speed_error_kmh: float = 9999.0
        self.dir_cos_sim: float = 0.0
        self.match_score: float = 0.0
        self.role_tag: str = "รอประเมิน"

        # Finite Difference Tracking (If this field represents a Position vector)
        self.diff_vel: Tuple[float, float, float] = (0.0, 0.0, 0.0)
        self.diff_speed_kmh: float = 0.0
        self.diff_cos_sim: float = 0.0
        self.diff_error_kmh: float = 9999.0

    def update(self, raw_bytes: bytes, curr_t: float, gt_vel: Tuple[float, float, float], gt_speed_kmh: float, gt_pos: Optional[Tuple[float, float, float]] = None):
        if not raw_bytes:
            return

        self.samples += 1
        if self.last_update_t > 0.0:
            dt = curr_t - self.last_update_t
            if 0.0005 < dt < 1.0:
                self.window_sec += dt
        self.last_update_t = curr_t

        is_changed = (self.last_raw is not None and raw_bytes != self.last_raw)
        if is_changed:
            self.ticks += 1

        if self.window_sec > 0.1:
            self.hz = self.ticks / self.window_sec

        try:
            if self.data_type == "VEC3" and len(raw_bytes) >= 12:
                v = struct.unpack_from("<fff", raw_bytes)
                if all(math.isfinite(x) for x in v):
                    prev_v = self.last_val
                    self.last_val = v
                    self.current_mag = vec3_mag(v)
                    self.current_speed_kmh = self.current_mag * 3.6

                    # 1. Direct Vector Correlation
                    if gt_speed_kmh > 15.0 and self.current_speed_kmh > 10.0:
                        self.speed_error_kmh = abs(self.current_speed_kmh - gt_speed_kmh)
                        self.dir_cos_sim = vec3_cos_sim(v, gt_vel)
                    else:
                        self.speed_error_kmh = 999.0
                        self.dir_cos_sim = 0.0

                    # 2. Finite Difference Correlation (if it acts as Position)
                    if prev_v is not None and is_changed and self.last_update_t > 0:
                        dt_change = max(0.005, curr_t - getattr(self, "_prev_change_t", curr_t - 0.03))
                        dx = (v[0] - prev_v[0]) / dt_change
                        dy = (v[1] - prev_v[1]) / dt_change
                        dz = (v[2] - prev_v[2]) / dt_change
                        if all(abs(c) < 2000.0 for c in (dx, dy, dz)):
                            self.diff_vel = (dx, dy, dz)
                            self.diff_speed_kmh = vec3_mag(self.diff_vel) * 3.6
                            if gt_speed_kmh > 15.0 and self.diff_speed_kmh > 10.0:
                                self.diff_error_kmh = abs(self.diff_speed_kmh - gt_speed_kmh)
                                self.diff_cos_sim = vec3_cos_sim(self.diff_vel, gt_vel)
                    if is_changed:
                        self._prev_change_t = curr_t

                    # 3. Calculate Role & Score
                    hz_score = min(1.0, self.hz / 35.0)
                    # Check if position match
                    if gt_pos and math.dist(v, gt_pos) < 50.0:
                        self.role_tag = "📍 Buffer Position (พิกัด)"
                        self.match_score = (hz_score * 0.4) + (max(0.0, self.diff_cos_sim) * 0.3) + (max(0.0, 1.0 - self.diff_error_kmh / 150.0) * 0.3)
                    elif self.dir_cos_sim >= 0.85 and self.speed_error_kmh < 40.0:
                        self.role_tag = "👑 Direct Velocity (เวกเตอร์ตรง)"
                        self.match_score = (hz_score * 0.3) + (self.dir_cos_sim * 0.4) + (max(0.0, 1.0 - self.speed_error_kmh / 80.0) * 0.3)
                    elif self.dir_cos_sim >= 0.90 and 0.8 <= self.current_mag <= 1.2:
                        self.role_tag = "🧭 Direction Unit Vector (ทิศทาง)"
                        self.match_score = (hz_score * 0.5) + (self.dir_cos_sim * 0.5)
                    elif self.diff_cos_sim >= 0.80 and self.diff_error_kmh < 50.0:
                        self.role_tag = "🚀 ΔPos Buffer (แปลงเป็นความเร็ว)"
                        self.match_score = (hz_score * 0.4) + (self.diff_cos_sim * 0.3) + (max(0.0, 1.0 - self.diff_error_kmh / 100.0) * 0.3)
                    elif self.hz >= 25.0:
                        self.role_tag = "⚡ High-Tick Kinematics"
                        self.match_score = hz_score * 0.5
                    else:
                        self.role_tag = "⚪ Low Activity"
                        self.match_score = 0.0

            elif self.data_type == "FLOAT" and len(raw_bytes) >= 4:
                val = struct.unpack_from("<f", raw_bytes)[0]
                if math.isfinite(val):
                    self.last_val = val
                    spd_est = abs(val) * 3.6
                    self.current_speed_kmh = spd_est
                    if gt_speed_kmh > 15.0:
                        self.speed_error_kmh = abs(spd_est - gt_speed_kmh)
                    hz_score = min(1.0, self.hz / 35.0)
                    if self.speed_error_kmh < 25.0:
                        self.role_tag = "🎯 Speed Scalar (สเกลาร์)"
                        self.match_score = (hz_score * 0.5) + (max(0.0, 1.0 - self.speed_error_kmh / 50.0) * 0.5)
                    elif self.hz >= 25.0:
                        self.role_tag = "⚡ High-Tick Scalar"
                        self.match_score = hz_score * 0.4
                    else:
                        self.role_tag = "⚪ Low Activity"
                        self.match_score = 0.0
        except Exception:
            pass

        self.last_raw = raw_bytes


# =========================================================================
# 🔍 Deep Buffer Analyzer Engine
# =========================================================================
class MoveBufferDeepAnalyzerEngine:
    def __init__(self, scanner: MemoryScanner, base_addr: int, cgame: int):
        self.scanner = scanner
        self.base_addr = base_addr
        self.cgame = cgame

        self.targets: List[Dict[str, Any]] = []
        self.active_target_idx: int = 0
        self.cached_move_ptrs: Dict[Tuple[int, int], int] = {} # (u_ptr, m_off) -> ptr

        self.trackers: Dict[str, OffsetFieldTracker] = {}
        self.init_trackers()

        # Ground Truth History
        self.gt_history: List[Tuple[float, Tuple[float, float, float]]] = []
        self.gt_vel: Tuple[float, float, float] = (0.0, 0.0, 0.0)
        self.gt_speed_kmh: float = 0.0
        self.last_gt_calc_t: float = 0.0

    def init_trackers(self):
        """กำหนดโครงสร้างกลุ่มออฟเซ็ตที่จะติดตามและวิเคราะห์"""
        self.trackers.clear()

        # 1. Segment A: Primary Client Interpolation Buffer (0x0180 - 0x02A0) in 0x24C0
        for off in range(0x0180, 0x02A0, 4):
            # Float Scalar
            k_f = f"0x24C0_0x{off:04X}_FLOAT"
            self.trackers[k_f] = OffsetFieldTracker(0x24C0, off, "FLOAT", f"0x24C0+0x{off:04X}")

            # Float Vec3 (for offsets aligned to 4 bytes)
            k_v = f"0x24C0_0x{off:04X}_VEC3"
            self.trackers[k_v] = OffsetFieldTracker(0x24C0, off, "VEC3", f"0x24C0+0x{off:04X} [Vec3]")

        # 2. Segment B: Speed & Vector Candidates (0x0E80 - 0x0EA8) in 0x24C0
        for off in range(0x0E80, 0x0EA8, 4):
            k_f = f"0x24C0_0x{off:04X}_FLOAT"
            self.trackers[k_f] = OffsetFieldTracker(0x24C0, off, "FLOAT", f"0x24C0+0x{off:04X}")
            k_v = f"0x24C0_0x{off:04X}_VEC3"
            self.trackers[k_v] = OffsetFieldTracker(0x24C0, off, "VEC3", f"0x24C0+0x{off:04X} [Vec3]")

        # 3. Segment C: Key 3D Vector Offsets in 0x24C0 (0x17D8, 0x22D0)
        for off in (0x17D0, 0x17D8, 0x22C8, 0x22D0):
            k_v = f"0x24C0_0x{off:04X}_VEC3"
            self.trackers[k_v] = OffsetFieldTracker(0x24C0, off, "VEC3", f"0x24C0+0x{off:04X} [3D Vec]")

        # 4. Segment D: Comparison Move 0x14B8 (0x0F40 - 0x0F60)
        for off in range(0x0F40, 0x0F60, 4):
            k_v = f"0x14B8_0x{off:04X}_VEC3"
            self.trackers[k_v] = OffsetFieldTracker(0x14B8, off, "VEC3", f"0x14B8+0x{off:04X} [Vec3]")

    def refresh_targets(self) -> List[Dict[str, Any]]:
        my_unit, _ = get_local_team(self.scanner, self.base_addr)
        my_pos = get_unit_pos(self.scanner, my_unit) if my_unit else None

        all_units = get_all_units(self.scanner, self.cgame)
        active = []
        for u_ptr, is_air in all_units:
            if u_ptr == my_unit or not is_air:
                continue
            st = get_unit_status(self.scanner, u_ptr, read_name=True)
            name = st[2] if (st and len(st) >= 3 and st[2]) else "AIR"
            state = st[1] if (st and len(st) >= 2) else 0
            if state >= 2:
                continue
            pos = get_unit_pos(self.scanner, u_ptr)
            if not pos or all(abs(p) < 0.1 for p in pos):
                continue
            dist = math.dist(my_pos, pos) if (my_pos and pos) else 9999.0

            active.append({
                "ptr": u_ptr,
                "name": name,
                "dist": dist,
                "pos": pos,
            })

        active.sort(key=lambda x: x["dist"])
        self.targets = active
        if self.active_target_idx >= len(active):
            self.active_target_idx = 0
        return active

    def get_current_target(self) -> Optional[Dict[str, Any]]:
        if not self.targets:
            return None
        return self.targets[self.active_target_idx]

    def update_ground_truth(self, u_ptr: int, curr_t: float):
        pos = get_unit_pos(self.scanner, u_ptr)
        if not pos:
            return

        self.gt_history.append((curr_t, pos))
        # Keep 0.5s window
        self.gt_history = [(t, p) for t, p in self.gt_history if curr_t - t <= 0.6]

        if len(self.gt_history) >= 2:
            t_old, p_old = self.gt_history[0]
            t_new, p_new = self.gt_history[-1]
            dt = max(1e-4, t_new - t_old)
            if dt >= 0.1:
                vx = (p_new[0] - p_old[0]) / dt
                vy = (p_new[1] - p_old[1]) / dt
                vz = (p_new[2] - p_old[2]) / dt
                self.gt_vel = (vx, vy, vz)
                self.gt_speed_kmh = vec3_mag(self.gt_vel) * 3.6
                self.last_gt_calc_t = curr_t

    def sample_step(self, curr_t: float):
        target = self.get_current_target()
        if not target:
            return

        u_ptr = target["ptr"]
        self.update_ground_truth(u_ptr, curr_t)
        gt_pos = target["pos"]

        # Read Move Pointers
        m_24c0 = self.cached_move_ptrs.get((u_ptr, 0x24C0))
        if m_24c0 is None:
            raw = self.scanner.read_mem(u_ptr + 0x24C0, 8)
            m_24c0 = struct.unpack("<Q", raw)[0] if (raw and len(raw) == 8) else 0
            self.cached_move_ptrs[(u_ptr, 0x24C0)] = m_24c0

        m_14b8 = self.cached_move_ptrs.get((u_ptr, 0x14B8))
        if m_14b8 is None:
            raw = self.scanner.read_mem(u_ptr + 0x14B8, 8)
            m_14b8 = struct.unpack("<Q", raw)[0] if (raw and len(raw) == 8) else 0
            self.cached_move_ptrs[(u_ptr, 0x14B8)] = m_14b8

        # 1. Read Block A: 0x24C0 (0x0180 to 0x02A0) in one single read for performance
        if is_valid_ptr(m_24c0):
            block_a = self.scanner.read_mem(m_24c0 + 0x0180, 0x0120) # 288 bytes
            if block_a and len(block_a) == 0x0120:
                for off in range(0x0180, 0x02A0, 4):
                    idx = off - 0x0180
                    # Float
                    kf = f"0x24C0_0x{off:04X}_FLOAT"
                    if kf in self.trackers:
                        self.trackers[kf].update(block_a[idx:idx+4], curr_t, self.gt_vel, self.gt_speed_kmh, gt_pos)
                    # Vec3
                    if idx + 12 <= len(block_a):
                        kv = f"0x24C0_0x{off:04X}_VEC3"
                        if kv in self.trackers:
                            self.trackers[kv].update(block_a[idx:idx+12], curr_t, self.gt_vel, self.gt_speed_kmh, gt_pos)

            # 2. Read Block B: 0x24C0 (0x0E80 to 0x0EA8)
            block_b = self.scanner.read_mem(m_24c0 + 0x0E80, 0x28)
            if block_b and len(block_b) == 0x28:
                for off in range(0x0E80, 0x0EA8, 4):
                    idx = off - 0x0E80
                    kf = f"0x24C0_0x{off:04X}_FLOAT"
                    if kf in self.trackers:
                        self.trackers[kf].update(block_b[idx:idx+4], curr_t, self.gt_vel, self.gt_speed_kmh, gt_pos)
                    if idx + 12 <= len(block_b):
                        kv = f"0x24C0_0x{off:04X}_VEC3"
                        if kv in self.trackers:
                            self.trackers[kv].update(block_b[idx:idx+12], curr_t, self.gt_vel, self.gt_speed_kmh, gt_pos)

            # 3. Read Block C: 0x17D8 and 0x22D0
            for off in (0x17D0, 0x17D8, 0x22C8, 0x22D0):
                kv = f"0x24C0_0x{off:04X}_VEC3"
                if kv in self.trackers:
                    raw_v = self.scanner.read_mem(m_24c0 + off, 12)
                    if raw_v:
                        self.trackers[kv].update(raw_v, curr_t, self.gt_vel, self.gt_speed_kmh, gt_pos)

        # 4. Read Block D: 0x14B8 (0x0F40 to 0x0F60)
        if is_valid_ptr(m_14b8):
            block_d = self.scanner.read_mem(m_14b8 + 0x0F40, 0x20)
            if block_d and len(block_d) == 0x20:
                for off in range(0x0F40, 0x0F60, 4):
                    idx = off - 0x0F40
                    if idx + 12 <= len(block_d):
                        kv = f"0x14B8_0x{off:04X}_VEC3"
                        if kv in self.trackers:
                            self.trackers[kv].update(block_d[idx:idx+12], curr_t, self.gt_vel, self.gt_speed_kmh, gt_pos)


# =========================================================================
# 🖥️ Real-Time Terminal Dashboard
# =========================================================================
def render_dashboard(engine: MoveBufferDeepAnalyzerEngine, elapsed_sec: float):
    target = engine.get_current_target()
    lines = []
    lines.append("\033[2J\033[H") # Clear screen
    lines.append("╔═══════════════════════════════════════════════════════════════════════════════════════════════════════╗")
    lines.append("║  🔍 MOVE BUFFER & INTERPOLATION DEEP ANALYZER — Frame-by-Frame Kinematics Decoder                    ║")
    lines.append(f"║  ⏱️ Elapsed: {elapsed_sec:5.1f}s | Targets: {len(engine.targets)} | Active Target Index: [{engine.active_target_idx + 1}/{max(1, len(engine.targets))}] (Press Tab/N to switch) ║")
    lines.append("╚═══════════════════════════════════════════════════════════════════════════════════════════════════════╝")

    if not target:
        lines.append("\n  \033[93m⚠️ กำลังค้นหาเป้าหมายทางอากาศในฉาก (No air target active in world)...\033[0m")
        lines.append("  กด \033[97m[Q]\033[0m เพื่อออก หรือรอเข้าสู่การบินในเกม\n")
        print("\n".join(lines))
        return

    # Target Info Banner
    t_name = target["name"]
    t_dist = target["dist"]
    t_ptr = hex(target["ptr"])
    t_pos = target["pos"]
    gt_spd = engine.gt_speed_kmh
    gt_v = engine.gt_vel

    lines.append(f"📍 \033[1;96mTarget: {t_name:12s}\033[0m | Ptr: {t_ptr} | Dist: \033[1;93m{t_dist:6.0f}m\033[0m | Pos: ({t_pos[0]:.1f}, {t_pos[1]:.1f}, {t_pos[2]:.1f})")
    lines.append(f"🎯 \033[1;92mGround Truth Motion:\033[0m Speed: \033[1;92m{gt_spd:5.1f} km/h\033[0m ({gt_spd/3.6:4.1f} m/s) | Vector: ({gt_v[0]:5.1f}, {gt_v[1]:5.1f}, {gt_v[2]:5.1f})")
    lines.append("─────────────────────────────────────────────────────────────────────────────────────────────────────────")

    # 1. Top Ranked Candidates (Highest Match Score)
    scored = [tr for tr in engine.trackers.values() if tr.hz >= 5.0 and tr.match_score > 0.1]
    scored.sort(key=lambda x: -x.match_score)

    lines.append("👑 \033[1;97mTOP RANKED CANDIDATES (เรียงตามคะแนนความถี่สูง + ความสอดคล้องทางฟิสิกส์):\033[0m")
    lines.append(f"{'Offset':<22s} {'Type':<6s} {'Tick Rate':<10s} {'Speed / Mag':<16s} {'Dir Cos':<9s} {'Score':<7s} {'Role & Recommendation'}")
    lines.append("─" * 105)

    if scored:
        for tr in scored[:6]:
            val_str = ""
            if tr.data_type == "VEC3":
                val_str = f"{tr.current_speed_kmh:5.1f} km/h"
                if "ΔPos" in tr.role_tag or "Position" in tr.role_tag:
                    val_str = f"Δ {tr.diff_speed_kmh:5.1f}km/h"
            else:
                val_str = f"{tr.current_speed_kmh:5.1f} km/h"

            cos_str = f"{tr.dir_cos_sim:+.2f}" if tr.data_type == "VEC3" and "Position" not in tr.role_tag else f"{tr.diff_cos_sim:+.2f}"
            color = "\033[92m" if tr.match_score >= 0.7 else ("\033[93m" if tr.match_score >= 0.4 else "\033[97m")

            lines.append(f"{color}{tr.label:<22s} {tr.data_type:<6s} {tr.hz:5.1f} Hz   {val_str:<16s} {cos_str:<9s} {tr.match_score*100:4.0f}%  {tr.role_tag}\033[0m")
    else:
        lines.append("  \033[90m(กำลังรวบรวมข้อมูลตัวอย่างตัวแปรในบัฟเฟอร์...)\033[0m")

    lines.append("─────────────────────────────────────────────────────────────────────────────────────────────────────────")

    # 2. Section: Client Interpolation Buffer Inspection (0x0180 - 0x0280)
    lines.append("📦 \033[1;93mSEGMENT A: 0x24C0 Client Interpolation Buffer (0x01A0 - 0x0280):\033[0m")
    lines.append(f"{'Offset':<16s} {'Tick Rate':<10s} {'Raw Float Triplet (f0, f1, f2)':<38s} {'Role Tag / Interpretation'}")
    lines.append("─" * 105)

    key_buf_offsets = [0x01A8, 0x01B8, 0x01D0, 0x01D8, 0x01EC, 0x01F4, 0x0208, 0x0210, 0x0224, 0x022C, 0x0240, 0x0248, 0x0260, 0x0264, 0x027C]
    for off in key_buf_offsets:
        kv = f"0x24C0_0x{off:04X}_VEC3"
        tr = engine.trackers.get(kv)
        if tr:
            v = tr.last_val if isinstance(tr.last_val, tuple) else (0.0, 0.0, 0.0)
            raw_str = f"({v[0]:8.2f}, {v[1]:8.2f}, {v[2]:8.2f})"
            hz_col = "\033[92m" if tr.hz >= 25.0 else ("\033[93m" if tr.hz >= 10.0 else "\033[90m")
            role_desc = tr.role_tag
            if "ΔPos" in tr.role_tag:
                role_desc += f" [Δspd={tr.diff_speed_kmh:.0f}km/h, cos={tr.diff_cos_sim:+.2f}]"
            elif "Direct" in tr.role_tag:
                role_desc += f" [spd={tr.current_speed_kmh:.0f}km/h, cos={tr.dir_cos_sim:+.2f}]"
            elif "Direction" in tr.role_tag:
                role_desc += f" [heading cos={tr.dir_cos_sim:+.2f}]"

            lines.append(f"  +0x{off:04X} [Vec3]  {hz_col}{tr.hz:5.1f} Hz\033[0m   {raw_str:<38s} {role_desc}")

    lines.append("─────────────────────────────────────────────────────────────────────────────────────────────────────────")

    # 3. Section: Segment B & Comparison (0x0E80 vs 0x14B8)
    lines.append("📊 \033[1;96mSEGMENT B & MULTI-MOVE COMPARISON (0x0E80-0x0E98 vs 0x14B8):\033[0m")
    lines.append(f"{'Offset / Channel':<24s} {'Tick Rate':<10s} {'Values':<34s} {'Physics Status'}")
    lines.append("─" * 105)

    comp_keys = [
        ("0x24C0_0x0E88_VEC3",  "0x24C0 + 0x0E88 [Vec3]"),
        ("0x24C0_0x0E90_FLOAT", "0x24C0 + 0x0E90 [Speed]"),
        ("0x24C0_0x22D0_VEC3",  "0x24C0 + 0x22D0 [3D Vec]"),
        ("0x24C0_0x17D8_VEC3",  "0x24C0 + 0x17D8 [Alt Vec]"),
        ("0x14B8_0x0F48_VEC3",  "0x14B8 + 0x0F48 [Target Alt]"),
    ]
    for key, lbl in comp_keys:
        tr = engine.trackers.get(key)
        if tr:
            val_str = ""
            if tr.data_type == "VEC3":
                v = tr.last_val if isinstance(tr.last_val, tuple) else (0.0, 0.0, 0.0)
                val_str = f"({v[0]:6.1f}, {v[1]:6.1f}, {v[2]:6.1f}) mag={tr.current_speed_kmh:4.0f}km/h"
            else:
                f_val = tr.last_val if isinstance(tr.last_val, float) else 0.0
                val_str = f"val={f_val:6.1f} (est={tr.current_speed_kmh:4.0f} km/h)"

            hz_col = "\033[92m" if tr.hz >= 25.0 else ("\033[93m" if tr.hz >= 10.0 else "\033[91m")
            status = tr.role_tag
            if tr.hz < 5.0:
                status += " \033[91m(Dagor Net Throttled)\033[0m"
            lines.append(f"  {lbl:<24s} {hz_col}{tr.hz:5.1f} Hz\033[0m   {val_str:<34s} {status}")

    lines.append("─────────────────────────────────────────────────────────────────────────────────────────────────────────")
    lines.append("🎮 \033[97mControls:\033[0m [\033[93mTab/N\033[0m] Next Target | [\033[93mP\033[0m] Prev Target | [\033[93mC\033[0m] Clear Stats | [\033[93mD\033[0m] Save Dump | [\033[91mQ\033[0m] Quit & Save")

    print("\n".join(lines))


# =========================================================================
# 💾 Report Saving
# =========================================================================
def save_reports(engine: MoveBufferDeepAnalyzerEngine) -> Tuple[str, str]:
    dumps_dir = os.path.join(PROJECT_ROOT, "dumps")
    os.makedirs(dumps_dir, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    json_path = os.path.join(dumps_dir, f"buffer_deep_analysis_{ts}.json")
    txt_path = os.path.join(dumps_dir, f"buffer_deep_analysis_{ts}.txt")

    data = {
        "recorded_at": time.time(),
        "timestamp_str": time.strftime("%Y-%m-%d %H:%M:%S"),
        "targets": engine.targets,
        "active_target": engine.get_current_target(),
        "ground_truth": {
            "speed_kmh": round(engine.gt_speed_kmh, 2),
            "vel": [round(x, 2) for x in engine.gt_vel],
        },
        "trackers": {}
    }

    for key, tr in engine.trackers.items():
        if tr.hz > 0.0 or tr.ticks > 0:
            data["trackers"][key] = {
                "move_off": hex(tr.move_off),
                "field_off": hex(tr.field_off),
                "data_type": tr.data_type,
                "label": tr.label,
                "hz": round(tr.hz, 1),
                "ticks": tr.ticks,
                "samples": tr.samples,
                "current_speed_kmh": round(tr.current_speed_kmh, 1),
                "speed_error_kmh": round(tr.speed_error_kmh, 1),
                "dir_cos_sim": round(tr.dir_cos_sim, 3),
                "diff_speed_kmh": round(tr.diff_speed_kmh, 1),
                "diff_cos_sim": round(tr.diff_cos_sim, 3),
                "diff_error_kmh": round(tr.diff_error_kmh, 1),
                "match_score": round(tr.match_score, 3),
                "role_tag": tr.role_tag,
                "last_val": tr.last_val,
            }

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)

    with open(txt_path, "w", encoding="utf-8") as f:
        f.write("=" * 95 + "\n")
        f.write(f"MOVE BUFFER & INTERPOLATION DEEP ANALYSIS REPORT — {time.strftime('%Y-%m-%d %H:%M:%S')}\n")
        f.write("=" * 95 + "\n\n")
        target = engine.get_current_target()
        if target:
            f.write(f"Target: {target['name']} ptr={hex(target['ptr'])} dist={target['dist']:.0f}m pos={target['pos']}\n")
            f.write(f"Ground Truth Speed: {engine.gt_speed_kmh:.1f} km/h | Vector: {engine.gt_vel}\n\n")

        f.write("-" * 95 + "\n")
        f.write(f"{'Offset':<22s} {'Type':<6s} {'Tick Rate':<10s} {'Speed':<14s} {'Cos Sim':<9s} {'Score':<8s} {'Role & Recommendation'}\n")
        f.write("-" * 95 + "\n")
        for key, tr in sorted(engine.trackers.items(), key=lambda x: -x[1].match_score):
            if tr.hz > 0.0 or tr.ticks > 0:
                f.write(f"{tr.label:<22s} {tr.data_type:<6s} {tr.hz:5.1f} Hz   {tr.current_speed_kmh:5.1f} km/h   {tr.dir_cos_sim:+.2f}     {tr.match_score*100:4.0f}%    {tr.role_tag}\n")

    return json_path, txt_path


# =========================================================================
# 🚀 Main Execution
# =========================================================================
def main():
    parser = argparse.ArgumentParser(description="Move Buffer & Interpolation Deep Analyzer")
    parser.add_argument("--duration", type=float, default=0, help="Run duration in seconds (0 = manual quit)")
    args = parser.parse_args()

    print("==========================================================================")
    print("🚀 [INIT] กำลังเริ่มต้นระบบ Move Buffer Deep Analyzer...")
    print("==========================================================================")

    pid = get_game_pid()
    if not pid:
        print("❌ ไม่พบ Process ของ War Thunder (aces)")
        sys.exit(1)

    print(f"[*] ตรวจพบ PID: {pid}")
    try:
        scanner = MemoryScanner(pid)
    except Exception as e:
        print(f"❌ ไม่สามารถเปิด Memory Scanner ได้: {e}")
        print("💡 โปรดตรวจสอบสิทธิ์ root / sudo")
        sys.exit(1)

    base_addr = get_game_base_address(pid)
    init_dynamic_offsets(scanner, base_addr)
    cgame = get_cgame_base(scanner, base_addr)
    if not cgame:
        print("❌ ไม่พบ CGame Base Address (DAT_MANAGER)")
        sys.exit(1)

    engine = MoveBufferDeepAnalyzerEngine(scanner, base_addr, cgame)
    print("🔍 กำลังค้นหาเป้าหมายเครื่องบิน...")
    targets = engine.refresh_targets()
    print(f"✈️ พบเป้าหมายทั้งหมด: {len(targets)} ลำ")

    old_term_settings = None
    if sys.stdin.isatty():
        old_term_settings = termios.tcgetattr(sys.stdin)
        tty.setcbreak(sys.stdin.fileno())

    start_t = time.time()
    last_render_t = 0.0
    last_target_scan_t = 0.0

    try:
        while True:
            curr_t = time.time()
            elapsed = curr_t - start_t
            if args.duration > 0 and elapsed >= args.duration:
                break

            # Refresh targets list every 1.0s
            if curr_t - last_target_scan_t >= 1.0:
                engine.refresh_targets()
                last_target_scan_t = curr_t

            # Sample step (high frequency: ~100Hz = 10ms)
            engine.sample_step(curr_t)

            # Render dashboard (10 FPS = 0.1s)
            if curr_t - last_render_t >= 0.1:
                render_dashboard(engine, elapsed)
                last_render_t = curr_t

            # Handle user keys
            key = check_key_pressed()
            if key:
                if key.lower() == 'q':
                    break
                elif key == '\t' or key.lower() == 'n':
                    if engine.targets:
                        engine.active_target_idx = (engine.active_target_idx + 1) % len(engine.targets)
                        engine.gt_history.clear()
                elif key.lower() == 'p':
                    if engine.targets:
                        engine.active_target_idx = (engine.active_target_idx - 1) % len(engine.targets)
                        engine.gt_history.clear()
                elif key.lower() == 'c':
                    engine.init_trackers()
                    engine.gt_history.clear()
                elif key.lower() == 'd':
                    jp, tp = save_reports(engine)
                    print(f"\n💾 บันทึกรายงานแล้ว: {jp}")
                    time.sleep(1.0)

            time.sleep(0.005)

    finally:
        if old_term_settings and sys.stdin.isatty():
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, old_term_settings)

    print("\n💾 กำลังบันทึกรายงานการวิเคราะห์...")
    jp, tp = save_reports(engine)
    print("==========================================================================")
    print(f"✅ บันทึกรายงานสำเร็จ:")
    print(f"   📄 JSON: {jp}")
    print(f"   📄 TXT : {tp}")
    print("==========================================================================")


if __name__ == "__main__":
    main()

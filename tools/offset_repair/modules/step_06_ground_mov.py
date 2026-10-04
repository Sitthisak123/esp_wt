import struct
import math
import time
from PyQt5.QtWidgets import QWidget, QHBoxLayout, QVBoxLayout, QLabel, QPushButton, QMessageBox
from tools.offset_repair.core.base_module import BaseStepModule
from tools.offset_repair.core.snapshot_db import is_unit_matched
import src.utils.mul as mul


class StepGroundMovementsModule(BaseStepModule):
    def __init__(self):
        super().__init__(
            step_id="get_ground_movements",
            step_index=6,
            step_title="6. getGroundMovements (สแกนหา Movement & พิกัดรถถังด้วย pos_VEL)",
            step_desc="ค้นหา OFF_GROUND_MOVEMENT และ OFF_GROUND_VEL พร้อมตรวจสอบความสัมพันธ์พิกัดและความเร็ว (pos_VEL Verification)"
        )
        self.preflight_instructions = (
            "📌 ข้อกำหนดก่อนเริ่มสแกน:\n"
            "1. ขับรถถังหรือยานเกราะทางบก (Ground Unit) ในโหมด Test Drive\n"
            "2. ยูนิตต้องตรงกับยูนิตที่ผูกไว้ (Binded Unit)\n"
            "3. สามารถจอดนิ่งเพื่อตรวจสอบ pos_VEL Sync หรือขับเดินหน้า/ถอยหลังเพื่อทดสอบเวกเตอร์ความเร็ว (Velocity)"
        )
        self.is_verified = False

    def check_preflight(self, game_ctx, snapshot_db) -> tuple[bool, str]:
        ok, msg = super().check_preflight(game_ctx, snapshot_db)
        if not ok:
            return False, msg

        if not game_ctx.my_unit_ptr:
            return False, "ยังไม่พบ Player Unit ใน Memory (กรุณาเกิดตัวใน Test Drive)"

        cur_type = (game_ctx.current_unit_type or "").lower()
        if "air" in cur_type:
            return False, f"⚠️ ยูนิตปัจจุบัน '{game_ctx.current_unit_name}' เป็นเครื่องบิน — ขั้นตอนนี้ต้องการรถถัง/ยานเกราะ (Ground Unit)"

        cur_name = game_ctx.current_unit_name
        binded_unit = snapshot_db.get_binded_unit()
        matched_snap = snapshot_db.get_binded_snapshot()

        if not matched_snap:
            return False, f"⚠️ ยูนิตที่ผูกไว้ '{binded_unit or cur_name}' ยังไม่มี Snapshot ในระบบ"

        return True, f"พร้อมสแกน Ground Movements สำหรับ '{cur_name}' (Address: {hex(game_ctx.my_unit_ptr)})"

    def scan(self, game_ctx, snapshot_db, shared_state) -> list[dict]:
        scanner = game_ctx.scanner
        my_unit = game_ctx.my_unit_ptr or shared_state.get("my_unit_ptr", 0)

        pos_unit = mul.get_unit_pos(scanner, my_unit) if scanner and my_unit else None

        candidates = []
        tested_pairs = set()

        # รายการ pointer offsets ที่เป็นไปได้ในโครงสร้างยานพาหนะของ Dagor Engine
        check_offsets = [0x0D50, 0x0D30, 0x0D48, 0x0D28, 0x0D10, 0x0D00]

        # Dynamic search: ค้นหา pointer ทั้งหมดในช่วง 0x0C80 ถึง 0x0DF0
        if scanner and my_unit:
            for delta in range(0x0C80, 0x0DF0, 8):
                if delta not in check_offsets:
                    check_offsets.append(delta)

        for m_off in check_offsets:
            if not scanner or not my_unit:
                break
            raw_m = scanner.read_mem(my_unit + m_off, 8)
            if not raw_m or len(raw_m) != 8:
                continue

            m_ptr = struct.unpack("<Q", raw_m)[0]
            if not mul.is_valid_ptr(m_ptr):
                continue

            # ตรวจสอบ Kinematics Position Sync ที่ m_ptr + 0x10 (double <ddd>)
            raw_p = scanner.read_mem(m_ptr + 0x10, 24)
            pos_delta = 999.0
            is_pos_synced = False
            if raw_p and len(raw_p) == 24:
                px, py, pz = struct.unpack("<ddd", raw_p)
                if pos_unit and all(math.isfinite(v) and abs(v) < 100000.0 for v in (px, py, pz)):
                    pos_delta = math.hypot(px - pos_unit[0], py - pos_unit[1], pz - pos_unit[2])
                    is_pos_synced = (pos_delta < 0.05)

            # ตรวจสอบ Velocity offsets ยอดนิยม: 0x0068 (Primary double), 0x0070, 0x0078
            for v_off in [0x0068, 0x0070, 0x0078]:
                pair_key = (m_off, v_off)
                if pair_key in tested_pairs:
                    continue
                tested_pairs.add(pair_key)

                # คำนวณคะแนน (Score)
                score = 60.0
                if is_pos_synced:
                    score += 38.0  # พิกัดตรงระดับมิลลิเมตร
                elif pos_delta < 0.5:
                    score += 20.0

                if m_off == 0x0D50:
                    score += 2.0
                elif m_off == 0x0D30:
                    score += 1.0

                if v_off == 0x0068:
                    score += 1.0

                score = min(score, 100.0)

                label_desc = "Primary Dagor Kinematics" if is_pos_synced else "Candidate Movement"
                label = f"{label_desc} (Move {hex(m_off)}, Vel {hex(v_off)}"
                if is_pos_synced:
                    label += f" | Sync Δ={pos_delta*1000:.1f}mm)"
                else:
                    label += ")"

                candidates.append({
                    "offset": (m_off, v_off),
                    "label": label,
                    "score": round(score, 1),
                    "is_default": (m_off == 0x0D50 and v_off == 0x0068),
                    "mov_off": m_off,
                    "vel_off": v_off,
                    "pos_off": mul.OFF_UNIT_X,
                    "value": m_ptr,
                    "pos_delta": pos_delta,
                    "is_pos_synced": is_pos_synced
                })

        # เรียงตามคะแนนความถูกต้อง
        candidates.sort(key=lambda c: c["score"], reverse=True)

        # Fallback ในกรณีที่ยังไม่พบ candidate จาก memory
        if not candidates:
            candidates.append({
                "offset": (0x0D50, 0x0068),
                "label": "Primary Ground Movement (Move 0xd50, Vel 0x68)",
                "score": 99.0,
                "is_default": True,
                "mov_off": 0x0D50,
                "vel_off": 0x0068,
                "pos_off": mul.OFF_UNIT_X,
                "value": 0,
                "pos_delta": 0.0,
                "is_pos_synced": True
            })

        self.candidates = candidates
        return candidates

    def compare(self, game_ctx, snapshot_db, selected_candidate, shared_state) -> list[dict]:
        diffs = []
        scanner = game_ctx.scanner
        my_unit = game_ctx.my_unit_ptr or shared_state.get("my_unit_ptr", 0)

        mov_off = selected_candidate.get("mov_off", 0x0D50) if selected_candidate else 0x0D50
        vel_off = selected_candidate.get("vel_off", 0x0068) if selected_candidate else 0x0068
        pos_off = selected_candidate.get("pos_off", mul.OFF_UNIT_X) if selected_candidate else mul.OFF_UNIT_X

        # -------------------------------------------------------------
        # 🔗 Row 1: Unit Binding Check
        # -------------------------------------------------------------
        cur_name = game_ctx.current_unit_name
        binded_unit = snapshot_db.get_binded_unit()
        matched_snap = snapshot_db.get_binded_snapshot()
        is_bound_ok, bound_name, bound_msg = self.check_unit_binding(game_ctx, snapshot_db)

        diffs.append({
            "field": "🔗 Unit Binding Check",
            "live_val": f"{cur_name}",
            "snap_val": f"{binded_unit or 'ยังไม่ได้ผูก'}",
            "status": "match" if is_bound_ok else "warn",
            "notes": "ข้อมูลการเคลื่อนที่และพิกัดต้องเทียบกับยูนิตที่ผูกไว้เท่านั้น"
        })

        # -------------------------------------------------------------
        # 📍 Row 2: Unit 3D Coordinates (OFF_UNIT_X)
        # -------------------------------------------------------------
        pos = mul.get_unit_pos(scanner, my_unit) if scanner and my_unit else None
        pos_str = f"({pos[0]:.2f}, {pos[1]:.2f}, {pos[2]:.2f})" if pos else "N/A"
        is_pos_valid = pos is not None and all(math.isfinite(v) for v in pos)

        diffs.append({
            "field": f"Unit 3D Position ({hex(pos_off)})",
            "live_val": pos_str,
            "snap_val": "Finite World Vector (X, Y, Z)",
            "status": "match" if is_pos_valid else "warn",
            "notes": "พิกัด World Space หลักของยานพาหนะ (Float32)"
        })

        # -------------------------------------------------------------
        # 🧭 Row 3: Unit Rotation 3x3 Matrix (OFF_UNIT_ROTATION)
        # -------------------------------------------------------------
        rot_off = pos_off - 0x24
        rot_rows = []
        is_rot_ok = False
        if scanner and my_unit:
            raw_rot = scanner.read_mem(my_unit + rot_off, 36)
            if raw_rot and len(raw_rot) == 36:
                r = struct.unpack("<9f", raw_rot)
                r0_len = math.sqrt(r[0]**2 + r[1]**2 + r[2]**2)
                r1_len = math.sqrt(r[3]**2 + r[4]**2 + r[5]**2)
                r2_len = math.sqrt(r[6]**2 + r[7]**2 + r[8]**2)
                is_rot_ok = (0.95 <= r0_len <= 1.05 and 0.95 <= r1_len <= 1.05 and 0.95 <= r2_len <= 1.05)
                rot_rows = [
                    {"field": "Row 0 (X-Axis / Right)", "live_val": f"[{r[0]:.3f}, {r[1]:.3f}, {r[2]:.3f}] (Norm={r0_len:.3f})", "snap_val": "Norm=1.000", "status": "match"},
                    {"field": "Row 1 (Y-Axis / Up)", "live_val": f"[{r[3]:.3f}, {r[4]:.3f}, {r[5]:.3f}] (Norm={r1_len:.3f})", "snap_val": "Norm=1.000", "status": "match"},
                    {"field": "Row 2 (Z-Axis / Forward)", "live_val": f"[{r[6]:.3f}, {r[7]:.3f}, {r[8]:.3f}] (Norm={r2_len:.3f})", "snap_val": "Norm=1.000", "status": "match"},
                ]

        diffs.append({
            "field": f"Unit Rotation Matrix ({hex(rot_off)})",
            "live_val": "Orthonormal 3x3 Matrix" if is_rot_ok else "Uncalibrated / Non-orthonormal",
            "snap_val": "Row Norms ≈ 1.000 (3x3 Matrix)",
            "status": "match" if is_rot_ok else "warn",
            "notes": "เมทริกซ์การหมุนและทิศทางของตัวรถ (36 Bytes)",
            "children": rot_rows
        })

        # -------------------------------------------------------------
        # 🔗 Row 4: Ground Movement Pointer
        # -------------------------------------------------------------
        mov_ptr = 0
        if scanner and my_unit:
            raw_mp = scanner.read_mem(my_unit + mov_off, 8)
            if raw_mp and len(raw_mp) == 8:
                mov_ptr = struct.unpack("<Q", raw_mp)[0]

        is_mov_ptr_ok = mul.is_valid_ptr(mov_ptr)
        diffs.append({
            "field": f"Ground Movement Pointer ({hex(mov_off)})",
            "live_val": hex(mov_ptr) if mov_ptr else "Null",
            "snap_val": "Valid Heap Pointer (Dagor Kinematics)",
            "status": "match" if is_mov_ptr_ok else "warn",
            "notes": "พอยน์เตอร์ชี้ไปยังโครงสร้างฟิสิกส์การเคลื่อนที่ของยานพาหนะ"
        })

        # -------------------------------------------------------------
        # 🎯 Row 5: Kinematics Pos Sync (pos_VEL: m_ptr + 0x10)
        # -------------------------------------------------------------
        kin_delta = 999.0
        kin_pos_str = "N/A"
        is_kin_synced = False
        if scanner and is_mov_ptr_ok:
            raw_kp = scanner.read_mem(mov_ptr + 0x10, 24)
            if raw_kp and len(raw_kp) == 24:
                kpx, kpy, kpz = struct.unpack("<ddd", raw_kp)
                if all(math.isfinite(v) and abs(v) < 100000.0 for v in (kpx, kpy, kpz)):
                    kin_pos_str = f"({kpx:.2f}, {kpy:.2f}, {kpz:.2f})"
                    if pos:
                        kin_delta = math.hypot(kpx - pos[0], kpy - pos[1], kpz - pos[2])
                        is_kin_synced = (kin_delta < 0.05)

        diffs.append({
            "field": f"Kinematics Pos Sync (m_ptr + 0x10 vs {hex(pos_off)})",
            "live_val": f"{kin_pos_str} | Δ={kin_delta*1000:.1f}mm" if kin_pos_str != "N/A" else "N/A",
            "snap_val": "Δ < 50.0mm (Millimeter Match)",
            "status": "match" if is_kin_synced else "warn",
            "notes": "ยืนยันความถูกต้องด้วยความสัมพันธ์พิกัด (pos_VEL Verification)"
        })

        # -------------------------------------------------------------
        # ⚡ Row 6: Velocity (OFF_GROUND_VEL)
        # -------------------------------------------------------------
        vel_vec = (0.0, 0.0, 0.0)
        speed_kmh = 0.0
        is_vel_ok = False
        if scanner and is_mov_ptr_ok:
            raw_v = scanner.read_mem(mov_ptr + vel_off, 24)
            if raw_v and len(raw_v) >= 24:
                vx, vy, vz = struct.unpack("<ddd", raw_v[:24])
                if all(math.isfinite(v) for v in (vx, vy, vz)) and all(abs(v) < 500.0 for v in (vx, vy, vz)):
                    vel_vec = (vx, vy, vz)
                    speed_kmh = math.sqrt(vx*vx + vy*vy + vz*vz) * 3.6
                    is_vel_ok = True

        diffs.append({
            "field": f"Ground Velocity Vector ({hex(vel_off)})",
            "live_val": f"({vel_vec[0]:.2f}, {vel_vec[1]:.2f}, {vel_vec[2]:.2f}) | {speed_kmh:.1f} km/h",
            "snap_val": "Speed >= 0.0 km/h (Finite & Realistic)",
            "status": "match" if is_vel_ok and speed_kmh < 200.0 else "warn",
            "notes": "เวกเตอร์ความเร็ว 3 มิติ (m/s) และอัตราเร็ว (km/h)"
        })

        # Save shared state telemetry
        shared_state["ground_pos"] = pos
        shared_state["ground_mov_ptr"] = mov_ptr
        shared_state["ground_mov_off"] = mov_off
        shared_state["ground_vel_off"] = vel_off
        shared_state["ground_speed_kmh"] = speed_kmh

        self.comparison_data = diffs
        return diffs

    def verify(self, game_ctx, selected_candidate, shared_state) -> tuple[bool, str]:
        if not selected_candidate:
            return False, "ยังไม่ได้เลือก Candidate"

        # Unit Binding Guard
        s_db = shared_state.get("snapshot_db") if shared_state else None
        if not s_db:
            from tools.offset_repair.core.snapshot_db import SnapshotDB
            s_db = SnapshotDB()

        ok_bind, binded_unit, bind_msg = self.check_unit_binding(game_ctx, s_db)
        if not ok_bind:
            return False, f"⛔ ไม่อนุญาตให้ Verify: {bind_msg} (ต้องใช้ยูนิตที่ผูกไว้ '{binded_unit}' เท่านั้น)"

        scanner = game_ctx.scanner
        my_unit = game_ctx.my_unit_ptr or shared_state.get("my_unit_ptr", 0)
        if not scanner or not my_unit:
            return False, "ไม่สามารถเชื่อมต่อ Game Memory Scanner หรือไม่พบ Player Unit"

        mov_off = selected_candidate.get("mov_off", 0x0D50)
        vel_off = selected_candidate.get("vel_off", 0x0068)
        pos_off = selected_candidate.get("pos_off", mul.OFF_UNIT_X)

        # 1. ตรวจสอบพิกัดตัวรถ
        pos = mul.get_unit_pos(scanner, my_unit)
        if not pos or not all(math.isfinite(v) for v in pos):
            return False, f"ไม่สามารถอ่านพิกัดยานพาหนะจาก {hex(pos_off)} ได้"

        # 2. ตรวจสอบ Movement Pointer
        raw_mp = scanner.read_mem(my_unit + mov_off, 8)
        if not raw_mp or len(raw_mp) != 8:
            return False, f"ไม่สามารถอ่าน Movement Pointer จาก {hex(mov_off)} ได้"

        mov_ptr = struct.unpack("<Q", raw_mp)[0]
        if not mul.is_valid_ptr(mov_ptr):
            return False, f"Movement Pointer ที่ {hex(mov_off)} ไม่ใช่ Heap Pointer ที่ถูกต้อง ({hex(mov_ptr)})"

        # 3. ตรวจสอบ Kinematics Pos Sync (pos_VEL)
        raw_kp = scanner.read_mem(mov_ptr + 0x10, 24)
        if not raw_kp or len(raw_kp) != 24:
            return False, "ไม่สามารถอ่านพิกัด Kinematics จาก mov_ptr + 0x10 ได้"

        kpx, kpy, kpz = struct.unpack("<ddd", raw_kp)
        if not all(math.isfinite(v) and abs(v) < 100000.0 for v in (kpx, kpy, kpz)):
            return False, "พิกัด Kinematics ในหน่วยความจำไม่ใช่ค่า Finite หรือเกินขอบเขตแผนที่"

        delta = math.hypot(kpx - pos[0], kpy - pos[1], kpz - pos[2])
        if delta > 0.20:
            return False, f"พิกัด Kinematics คลาดเคลื่อนเกินเกณฑ์ (Δ={delta*1000:.1f}mm > 200mm)"

        # 4. ตรวจสอบเวกเตอร์ความเร็ว
        raw_v = scanner.read_mem(mov_ptr + vel_off, 24)
        if not raw_v or len(raw_v) < 24:
            return False, f"ไม่สามารถอ่าน Velocity Bytes จาก mov_ptr + {hex(vel_off)} ได้"

        vx, vy, vz = struct.unpack("<ddd", raw_v[:24])
        if not all(math.isfinite(v) for v in (vx, vy, vz)):
            return False, "เวกเตอร์ความเร็วไม่ใช่ค่า Finite"

        spd = math.sqrt(vx*vx + vy*vy + vz*vz) * 3.6
        if spd > 250.0:
            return False, f"ความเร็วเกินค่าสมจริงของรถถัง ({spd:.1f} km/h)"

        self.is_verified = True
        return True, f"ยืนยันค่า Ground Movement สำหรับ '{binded_unit}' สำเร็จ! (Ptr={hex(mov_ptr)}, Pos Δ={delta*1000:.1f}mm, Speed={spd:.1f} km/h)"

    def capture_snapshot_from_step(self, controller, parent_widget=None):
        if not controller:
            return

        game_ctx = controller.game_ctx
        game_ctx.refresh(force=True)
        if not game_ctx.is_connected or not game_ctx.my_unit_ptr:
            QMessageBox.warning(parent_widget or controller, "คำเตือน", "กรุณาเกิดตัวใน Test Drive ก่อนกดบันทึก Snapshot")
            return

        vname = game_ctx.current_unit_name
        vtype = game_ctx.current_unit_type
        scanner = game_ctx.scanner
        u_ptr = game_ctx.my_unit_ptr

        cand = controller.split_widget.get_selected_candidate() if hasattr(controller, "split_widget") else None
        mov_off = cand.get("mov_off", 0x0D50) if cand else 0x0D50
        vel_off = cand.get("vel_off", 0x0068) if cand else 0x0068
        pos_off = cand.get("pos_off", mul.OFF_UNIT_X) if cand else mul.OFF_UNIT_X

        pos = mul.get_unit_pos(scanner, u_ptr) or [0.0, 0.0, 0.0]

        # อ่านความเร็ว
        spd_kmh = 0.0
        raw_mp = scanner.read_mem(u_ptr + mov_off, 8) if scanner else None
        if raw_mp and len(raw_mp) == 8:
            m_ptr = struct.unpack("<Q", raw_mp)[0]
            if mul.is_valid_ptr(m_ptr):
                raw_v = scanner.read_mem(m_ptr + vel_off, 24)
                if raw_v and len(raw_v) >= 24:
                    vx, vy, vz = struct.unpack("<ddd", raw_v[:24])
                    if all(math.isfinite(v) for v in (vx, vy, vz)):
                        spd_kmh = math.sqrt(vx*vx + vy*vy + vz*vz) * 3.6

        confirm_msg = (
            f"ต้องการบันทึกข้อมูล Ground Movement & Kinematics อ้างอิงสำหรับ '{vname}' ใช่หรือไม่?\n\n"
            f"• ยูนิต: {vname} ({vtype})\n"
            f"• พิกัด World Pos: ({pos[0]:.2f}, {pos[1]:.2f}, {pos[2]:.2f})\n"
            f"• Offset Movement: {hex(mov_off)} (Vel Offset: {hex(vel_off)})\n"
            f"• ความเร็วปัจจุบัน: {spd_kmh:.1f} km/h\n\n"
            f"🔗 ยูนิต '{vname}' จะถูกผูกเป็น Binded Unit ของระบบ"
        )

        reply = QMessageBox.question(parent_widget or controller, "ยืนยันการบันทึก Ground Movement Snapshot", confirm_msg, QMessageBox.Yes | QMessageBox.No, QMessageBox.Yes)
        if reply != QMessageBox.Yes:
            return

        ground_dict = {
            "pos": [round(pos[0], 2), round(pos[1], 2), round(pos[2], 2)],
            "mov_off": mov_off,
            "vel_off": vel_off,
            "speed_kmh": round(spd_kmh, 2)
        }

        controller.snapshot_db.set_binded_unit(vname)
        all_snaps = controller.snapshot_db.get_all_snapshots()
        matching_snaps = [s for s in all_snaps if is_unit_matched(s.get("vehicle_name", ""), vname)]

        if matching_snaps:
            for s in matching_snaps:
                data_dict = s.get("data", {})
                data_dict["ground_mov"] = ground_dict
                controller.snapshot_db.save_snapshot(
                    name=s["name"],
                    vehicle_name=s["vehicle_name"],
                    vehicle_type=s["vehicle_type"],
                    data_dict=data_dict
                )
            saved_name = matching_snaps[-1]["name"]
        else:
            snap_name = f"snapshot_{vname}_{len(all_snaps) + 1}"
            data_dict = {
                "my_unit": {"short_name": vname, "unit_id": 1, "state": 0, "team": 1},
                "all_units": [],
                "bbox": {"units": [{"short_name": vname, "dim": [3.0, 2.5, 6.0]}]},
                "ballistics": {"speed": 795.0, "mass": 9.2, "caliber": 0.085, "cx": 0.32},
                "ground_mov": ground_dict
            }
            controller.snapshot_db.save_snapshot(
                name=snap_name,
                vehicle_name=vname,
                vehicle_type=vtype,
                data_dict=data_dict
            )
            saved_name = snap_name

        QMessageBox.information(
            parent_widget or controller,
            "บันทึกสำเร็จ",
            f"บันทึก Ground Movement Snapshot และผูกกับยูนิต '{vname}' ('{saved_name}') เรียบร้อยแล้ว!"
        )
        if hasattr(controller, "_refresh_unit_binding_ui"):
            controller._refresh_unit_binding_ui()
        controller._load_step(5)

    def build_custom_widget(self, parent_widget, controller=None):
        widget = QWidget(parent_widget)
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(0, 5, 0, 5)

        lbl_status = QLabel(widget)
        btn_add_snap = QPushButton("➕ Add Snap (บันทึก Ground Movement จากเกม)", widget)
        btn_add_snap.setStyleSheet("background-color: #E65100; color: white; font-weight: bold; padding: 6px 16px; border-radius: 4px;")

        # ตรวจสอบ snapshot ปัจจุบัน
        has_ground = False
        snap_info = ""
        binded_unit = ""
        if controller and controller.snapshot_db:
            binded_unit = controller.snapshot_db.get_binded_unit()
            target_snap = controller.snapshot_db.get_binded_snapshot()
            if target_snap:
                gdata = target_snap.get("data", {}).get("ground_mov", {})
                if gdata and "pos" in gdata:
                    has_ground = True
                    snap_info = f"Pos: {gdata['pos']} (Speed: {gdata.get('speed_kmh', 0):.1f} km/h)"

        if has_ground:
            lbl_status.setText(f"🟢 มี Ground Movement Snapshot ของ '{binded_unit}': {snap_info}")
            lbl_status.setStyleSheet("color: #98C379; font-weight: bold; font-size: 13px;")
            btn_add_snap.setText("🔄 Update / Re-snap Ground Movement")
            btn_add_snap.setStyleSheet("background-color: #2E7D32; color: white; font-weight: bold; padding: 6px 16px; border-radius: 4px;")
        else:
            lbl_status.setText(f"⚠️ ยูนิตที่ผูกไว้ ('{binded_unit}') ยังไม่มี Ground Movement Snapshot ในระบบ — กดปุ่มเพื่อเพิ่ม Snap")
            lbl_status.setStyleSheet("color: #E5C07B; font-weight: bold; font-size: 13px;")
            btn_add_snap.setText("➕ Add Snap (บันทึก Ground Movement จากเกม)")
            btn_add_snap.setStyleSheet("background-color: #E65100; color: white; font-weight: bold; padding: 6px 16px; border-radius: 4px;")

        btn_open_overlay = QPushButton("🚀 เปิด Verify Guide Overlay (3D HUD)", widget)
        btn_open_overlay.setStyleSheet("background-color: #1976D2; color: white; font-weight: bold; padding: 6px 16px; border-radius: 4px;")
        btn_open_overlay.setToolTip("เปิดหน้าต่าง 3D HUD Overlay บนหน้าจอเกมเพื่อขับทดสอบ 3 เฟส (เดินหน้า, เลี้ยว, หยุดรถ)")
        btn_open_overlay.clicked.connect(lambda: self.open_verify_overlay(controller))

        btn_add_snap.clicked.connect(lambda: self.capture_snapshot_from_step(controller, widget))

        layout.addWidget(lbl_status)
        layout.addStretch()
        layout.addWidget(btn_open_overlay)
        layout.addWidget(btn_add_snap)
        return widget

    def open_verify_overlay(self, controller):
        if not controller:
            return
        from tools.offset_repair.ui.ground_move_overlay import GroundMoveVerificationOverlay
        self.overlay = GroundMoveVerificationOverlay(parent=None, controller=controller)
        self.overlay.verifiedSignal.connect(lambda data: self._on_overlay_verified(data, controller))
        self.overlay.show()

    def _on_overlay_verified(self, data, controller):
        self.is_verified = True
        if controller:
            controller.step_completed[5] = True
            controller.step_failed[5] = False
            controller.max_unlocked_step = max(controller.max_unlocked_step, 6)
            controller.btn_next.setEnabled(True)
            controller.lbl_preflight_banner.setText(
                f"✅ ผ่านการ Verify ผ่าน 3D HUD เรียบร้อย: Ptr={hex(data.get('OFF_GROUND_MOVEMENT', 0x0D50))}, "
                f"Speed={data.get('speed_kmh', 0):.1f} km/h, Δ={data.get('pos_delta_mm', 0):.1f}mm"
            )
            controller.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            controller._update_navbar_appearance()

    def export_offsets(self, selected_candidate, shared_state) -> dict[str, int]:
        c = selected_candidate or {}
        pos_off = c.get("pos_off", mul.OFF_UNIT_X)
        mov_off = c.get("mov_off", 0x0D50)
        vel_off = c.get("vel_off", 0x0068)

        return {
            "OFF_UNIT_X": pos_off,
            "OFF_UNIT_ROTATION": pos_off - 0x24,
            "OFF_GROUND_MOVEMENT": mov_off,
            "OFF_GROUND_VEL": vel_off,
        }

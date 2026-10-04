import struct
import math
from PyQt5.QtWidgets import QWidget, QHBoxLayout, QPushButton, QLabel, QMessageBox
from tools.offset_repair.core.base_module import BaseStepModule
import src.utils.mul as mul


def _normalize_name(name: str) -> str:
    return (name or "").replace('\xa0', ' ').strip().lower()


def _find_target_snapshot(all_snaps: list, unit_name: str) -> dict:
    if not all_snaps:
        return None
    norm_cur = _normalize_name(unit_name)
    matching = [s for s in all_snaps if _normalize_name(s.get("vehicle_name")) == norm_cur or norm_cur in _normalize_name(s.get("vehicle_name"))]
    # Priority 1: ยูนิตตรงกัน และมีข้อมูล ballistics (เอาตัวล่าสุดที่บันทึก)
    for s in reversed(matching):
        if s.get("data", {}).get("ballistics"):
            return s
    # Priority 2: ยูนิตตรงกัน (เอาตัวล่าสุด)
    if matching:
        return matching[-1]
    # Priority 3: ยูนิตใดๆ ที่มีข้อมูล ballistics (เอาตัวล่าสุด)
    for s in reversed(all_snaps):
        if s.get("data", {}).get("ballistics"):
            return s
    # Fallback: snapshot ล่าสุดในระบบ
    return all_snaps[-1]


class StepBallisticsModule(BaseStepModule):
    def __init__(self):
        super().__init__(
            step_id="get_ballistics",
            step_index=5,
            step_title="5. getBallistics_profile (สแกนหา Ballistic Layout & กระสุน)",
            step_desc="ค้นหาพอยเตอร์ระบบอาวุธ (OFF_WEAPON_PTR) และโครงสร้าง Ballistic Layout (Speed, Mass, Caliber, Cx, Max Dist) พร้อมเทียบกับ Snapshot"
        )
        self.preflight_instructions = (
            "📌 ข้อกำหนดก่อนเริ่มสแกน:\n"
            "1. เข้า Test Drive ด้วยยูนิตที่มีปืนใหญ่/ปืนกล (ระบบจะอ่านค่าพอยเตอร์อาวุธและฟิสิกส์กระสุนจริงจาก Memory)\n"
            "2. หากค่ากระสุนไม่ตรงกับ Snapshot หรือยังไม่มี Snapshot สามารถกดปุ่ม [➕ Add Snap] เพื่อบันทึกค่าสดจากปืนได้ทันที\n"
            "3. ตรวจสอบให้แน่ใจว่ากระสุนโหลดพร้อมยิง เพื่อให้อ่านค่าได้แม่นยำสูงสุด"
        )
        self.is_verified = False
        self.verified_message = ""

    def _find_weapon_ptr(self, game_ctx, shared_state=None) -> int:
        scanner = game_ctx.scanner
        if not scanner:
            return 0

        cgame = game_ctx.cgame_ptr or (shared_state.get("cgame_ptr", 0) if shared_state else 0)
        my_unit = game_ctx.my_unit_ptr or (shared_state.get("my_unit_ptr", 0) if shared_state else 0)

        # Priority 1: cgame + OFF_WEAPON_PTR (Primary Global Weapon Pointer)
        if cgame and mul.is_valid_ptr(cgame):
            raw = scanner.read_mem(cgame + mul.OFF_WEAPON_PTR, 8)
            if raw and len(raw) == 8:
                cand = struct.unpack("<Q", raw)[0]
                if mul.is_valid_ptr(cand) and cand < 0x7FF000000000:
                    return cand

        # Priority 2: my_unit + OFF_WEAPON_PTR (Fallback per-unit weapon)
        if my_unit and mul.is_valid_ptr(my_unit):
            raw = scanner.read_mem(my_unit + mul.OFF_WEAPON_PTR, 8)
            if raw and len(raw) == 8:
                cand = struct.unpack("<Q", raw)[0]
                if mul.is_valid_ptr(cand) and cand < 0x7FF000000000:
                    return cand

        # Priority 3: Shared state
        if shared_state and "weapon_ptr" in shared_state:
            cand = shared_state["weapon_ptr"]
            if mul.is_valid_ptr(cand):
                return cand

        return 0

    def check_preflight(self, game_ctx, snapshot_db) -> tuple[bool, str]:
        ok, msg = super().check_preflight(game_ctx, snapshot_db)
        if not ok:
            return False, msg

        cgame = game_ctx.cgame_ptr
        if not cgame and game_ctx.scanner and game_ctx.base_address:
            game_ctx.refresh(force=True)
            cgame = game_ctx.cgame_ptr

        if not cgame:
            return False, "ยังไม่พบ CGame Pointer จากขั้นตอนก่อนหน้า"

        weapon_ptr = self._find_weapon_ptr(game_ctx)
        if not weapon_ptr:
            return False, "⚠️ ยังไม่พบพอยเตอร์ระบบอาวุธ (Weapon Pointer) กรุณาเข้า Test Drive และขับยานพาหนะที่มีอาวุธ"

        cur_name = game_ctx.current_unit_name
        all_snaps = snapshot_db.get_all_snapshots()
        target_snap = _find_target_snapshot(all_snaps, cur_name)

        if target_snap and target_snap.get("data", {}).get("ballistics"):
            return True, f"พร้อมสแกนโครงสร้าง Ballistics (มียูนิต Snapshot: {target_snap.get('vehicle_name')})"
        elif all_snaps:
            return True, f"พร้อมสแกนโครงสร้าง Ballistics (ยังไม่มี Ballistics ตรงกับ '{cur_name}' - กด [➕ Add Snap] เพื่อบันทึก)"
        else:
            return True, f"พร้อมสแกนโครงสร้าง Ballistics (ยังไม่มี Snapshot ในระบบ - กด [➕ Add Snap] เพื่อบันทึก)"

    def scan(self, game_ctx, snapshot_db, shared_state) -> list[dict]:
        scanner = game_ctx.scanner
        weapon_ptr = self._find_weapon_ptr(game_ctx, shared_state)
        if weapon_ptr and shared_state is not None:
            shared_state["weapon_ptr"] = weapon_ptr

        candidates = []
        # Layout มาตรฐาน Verified 2026 (Speed 0x2118, Base 0x2120)
        candidates.append({
            "offset": 0x2118,
            "label": "Layout Verified 2026 (Speed 0x2118, Base 0x2120)",
            "score": 98.0,
            "is_default": True,
            "base_off": 0x2120,
            "speed_off": 0x2118,
            "mass_off": 0x2124,
            "caliber_off": 0x2128,
            "cx_off": 0x212C,
            "max_dist_off": 0x2130,
        })

        # Layout Legacy Shift (Speed 0x2108, Base 0x2110)
        candidates.append({
            "offset": 0x2108,
            "label": "Layout Legacy Shift (Speed 0x2108, Base 0x2110)",
            "score": 80.0,
            "is_default": False,
            "base_off": 0x2110,
            "speed_off": 0x2108,
            "mass_off": 0x2114,
            "caliber_off": 0x2118,
            "cx_off": 0x211C,
            "max_dist_off": 0x2120,
        })

        # Dynamic scanner: ถ้า weapon_ptr มีอยู่ ลองสแกนหาตำแหน่ง speed และ caliber อื่นๆ หากมี
        if scanner and weapon_ptr:
            raw_chunk = scanner.read_mem(weapon_ptr + 0x2000, 0x300)
            if raw_chunk and len(raw_chunk) >= 0x100:
                for off in range(0, len(raw_chunk) - 32, 4):
                    try:
                        sp = struct.unpack_from("<f", raw_chunk, off)[0]
                        if 250.0 < sp < 2200.0:
                            for cal_delta in [0x10, 0x14, 0x18]:
                                cal = struct.unpack_from("<f", raw_chunk, off + cal_delta)[0]
                                if 0.007 < cal < 0.200:
                                    real_sp_off = 0x2000 + off
                                    real_cal_off = real_sp_off + cal_delta
                                    if real_sp_off not in (0x2118, 0x2108):
                                        candidates.append({
                                            "offset": real_sp_off,
                                            "label": f"Dynamic Scan Layout (Speed {hex(real_sp_off)}, Caliber {hex(real_cal_off)})",
                                            "score": 85.0,
                                            "is_default": False,
                                            "base_off": real_sp_off + 0x08,
                                            "speed_off": real_sp_off,
                                            "mass_off": real_sp_off + 0x0C,
                                            "caliber_off": real_cal_off,
                                            "cx_off": real_cal_off + 0x04,
                                            "max_dist_off": real_cal_off + 0x08,
                                        })
                                        break
                    except Exception:
                        pass

        self.candidates = candidates
        return candidates

    def compare(self, game_ctx, snapshot_db, selected_candidate, shared_state) -> list[dict]:
        diffs = []
        scanner = game_ctx.scanner
        weapon_ptr = self._find_weapon_ptr(game_ctx, shared_state)
        if weapon_ptr and shared_state is not None:
            shared_state["weapon_ptr"] = weapon_ptr

        speed_off = selected_candidate.get("speed_off", 0x2118) if selected_candidate else 0x2118
        mass_off = selected_candidate.get("mass_off", 0x2124) if selected_candidate else 0x2124
        caliber_off = selected_candidate.get("caliber_off", 0x2128) if selected_candidate else 0x2128
        cx_off = selected_candidate.get("cx_off", 0x212C) if selected_candidate else 0x212C
        dist_off = selected_candidate.get("max_dist_off", 0x2130) if selected_candidate else 0x2130

        # Row 1: Weapon Pointer
        diffs.append({
            "field": "Weapon Pointer (OFF_WEAPON_PTR)",
            "live_val": f"{hex(mul.OFF_WEAPON_PTR)} -> {hex(weapon_ptr)}",
            "snap_val": hex(mul.OFF_WEAPON_PTR),
            "status": "match" if mul.is_valid_ptr(weapon_ptr) else "warn",
            "notes": "พอยเตอร์ฐานระบบอาวุธ (CGame / Unit Weapon)"
        })

        # ดึง Snapshot ที่เกี่ยวข้อง (ใช้ฟังก์ชันค้นหาล่าสุด)
        cur_name = game_ctx.current_unit_name
        all_snaps = snapshot_db.get_all_snapshots()
        target_snap = _find_target_snapshot(all_snaps, cur_name)

        snap_ballistics = target_snap.get("data", {}).get("ballistics", {}) if target_snap else {}
        has_snap_data = bool(snap_ballistics)

        target_base = weapon_ptr
        if scanner and target_base:
            # 1. Speed
            raw_sp = scanner.read_mem(target_base + speed_off, 4)
            live_sp = struct.unpack("<f", raw_sp)[0] if raw_sp else 0.0
            if has_snap_data and "speed" in snap_ballistics:
                snap_sp = snap_ballistics["speed"]
                sp_match = 100.0 < live_sp < 2500.0 and abs(live_sp - snap_sp) < 5.0
                snap_sp_str = f"{snap_sp:.1f} m/s"
                sp_status = "match" if sp_match else "warn"
            else:
                snap_sp_str = "N/A"
                sp_status = "warn"

            diffs.append({
                "field": f"Muzzle Speed ({hex(speed_off)})",
                "live_val": f"{live_sp:.1f} m/s",
                "snap_val": snap_sp_str,
                "status": sp_status,
                "notes": "ความเร็วต้นกระสุน (Muzzle Velocity)"
            })

            # 2. Caliber
            raw_cal = scanner.read_mem(target_base + caliber_off, 4)
            live_cal = struct.unpack("<f", raw_cal)[0] if raw_cal else 0.0
            if has_snap_data and "caliber" in snap_ballistics:
                snap_cal = snap_ballistics["caliber"]
                cal_match = abs(live_cal - snap_cal) < 0.002
                snap_cal_str = f"{snap_cal*1000:.1f} mm"
                cal_status = "match" if cal_match else "warn"
            else:
                snap_cal_str = "N/A"
                cal_status = "warn"

            diffs.append({
                "field": f"Bullet Caliber ({hex(caliber_off)})",
                "live_val": f"{live_cal*1000:.1f} mm ({live_cal:.4f}m)",
                "snap_val": snap_cal_str,
                "status": cal_status,
                "notes": "ขนาดเส้นผ่านศูนย์กลางกระสุน (Caliber)"
            })

            # 3. Mass
            raw_mass = scanner.read_mem(target_base + mass_off, 4)
            live_mass = struct.unpack("<f", raw_mass)[0] if raw_mass else 0.0
            if has_snap_data and "mass" in snap_ballistics:
                snap_mass = snap_ballistics["mass"]
                mass_match = abs(live_mass - snap_mass) < 0.1
                snap_mass_str = f"{snap_mass:.2f} kg"
                mass_status = "match" if mass_match else "warn"
            else:
                snap_mass_str = "N/A"
                mass_status = "warn"

            diffs.append({
                "field": f"Bullet Mass ({hex(mass_off)})",
                "live_val": f"{live_mass:.2f} kg",
                "snap_val": snap_mass_str,
                "status": mass_status,
                "notes": "น้ำหนักกระสุน (Projectile Mass)"
            })

            # 4. Cx (Drag Coefficient)
            raw_cx = scanner.read_mem(target_base + cx_off, 4)
            live_cx = struct.unpack("<f", raw_cx)[0] if raw_cx else 0.0
            if has_snap_data and "cx" in snap_ballistics:
                snap_cx = snap_ballistics["cx"]
                cx_match = abs(live_cx - snap_cx) < 0.02
                snap_cx_str = f"{snap_cx:.4f}"
                cx_status = "match" if cx_match else "warn"
            else:
                snap_cx_str = "N/A"
                cx_status = "warn"

            diffs.append({
                "field": f"Drag Coefficient Cx ({hex(cx_off)})",
                "live_val": f"{live_cx:.4f}",
                "snap_val": snap_cx_str,
                "status": cx_status,
                "notes": "สัมประสิทธิ์แรงต้านอากาศ (Drag Coeff)"
            })

            # 5. Max Distance
            raw_dist = scanner.read_mem(target_base + dist_off, 4)
            live_dist = struct.unpack("<f", raw_dist)[0] if raw_dist else 0.0
            if has_snap_data and "max_distance" in snap_ballistics:
                snap_dist = snap_ballistics["max_distance"]
                dist_match = abs(live_dist - snap_dist) < 50.0
                snap_dist_str = f"{snap_dist:.0f} m"
                dist_status = "match" if dist_match else "warn"
            else:
                snap_dist_str = "N/A"
                dist_status = "warn"

            diffs.append({
                "field": f"Max Range ({hex(dist_off)})",
                "live_val": f"{live_dist:.0f} m",
                "snap_val": snap_dist_str,
                "status": dist_status,
                "notes": "ระยะทำการยิงสูงสุด (Max Distance)"
            })
        else:
            diffs.append({
                "field": "Ballistics Data",
                "live_val": "ไม่พบ Target Weapon Pointer",
                "snap_val": "N/A",
                "status": "warn",
                "notes": "กรุณาตรวจสอบว่าอยู่ในห้อง Test Drive และมีรถถัง/เครื่องบิน"
            })

        self.comparison_data = diffs
        return diffs

    def verify(self, game_ctx, selected_candidate, shared_state) -> tuple[bool, str]:
        if not selected_candidate:
            return False, "ยังไม่ได้เลือก Candidate"

        weapon_ptr = self._find_weapon_ptr(game_ctx, shared_state)
        if not weapon_ptr or not mul.is_valid_ptr(weapon_ptr):
            return False, "ไม่พบ Weapon Pointer ที่ถูกต้อง"

        scanner = game_ctx.scanner
        if not scanner:
            return False, "Game Scanner ยังไม่ได้เชื่อมต่อ"

        speed_off = selected_candidate.get("speed_off", 0x2118)
        caliber_off = selected_candidate.get("caliber_off", 0x2128)
        mass_off = selected_candidate.get("mass_off", 0x2124)

        raw_sp = scanner.read_mem(weapon_ptr + speed_off, 4)
        raw_cal = scanner.read_mem(weapon_ptr + caliber_off, 4)
        raw_mass = scanner.read_mem(weapon_ptr + mass_off, 4)

        if not raw_sp or not raw_cal or not raw_mass:
            return False, "ไม่สามารถอ่านข้อมูล Ballistics จาก Memory ได้"

        live_sp = struct.unpack("<f", raw_sp)[0]
        live_cal = struct.unpack("<f", raw_cal)[0]
        live_mass = struct.unpack("<f", raw_mass)[0]

        # ตรวจสอบขอบเขตทางฟิสิกส์
        if not (150.0 <= live_sp <= 2500.0):
            return False, f"ความเร็วต้นกระสุน ({live_sp:.1f} m/s) ไม่อยู่ในช่วงที่สมเหตุสมผล (150 - 2500 m/s)"
        if not (0.005 <= live_cal <= 0.250):
            return False, f"ขนาดกระสุน ({live_cal*1000:.1f} mm) ไม่อยู่ในช่วงที่สมเหตุสมผล (5 - 250 mm)"
        if not (0.005 <= live_mass <= 250.0):
            return False, f"มวลกระสุน ({live_mass:.2f} kg) ไม่อยู่ในช่วงที่สมเหตุสมผล (0.005 - 250 kg)"

        self.is_verified = True
        self.verified_message = f"Speed={live_sp:.1f} m/s, Caliber={live_cal*1000:.1f}mm, Mass={live_mass:.2f}kg"
        return True, f"ยืนยันค่า Ballistics สำเร็จ: {self.verified_message}"

    def capture_snapshot_from_step(self, controller, parent_widget=None):
        if not controller:
            return
        scanner = controller.game_ctx.scanner
        if not scanner:
            QMessageBox.warning(parent_widget or controller, "ข้อผิดพลาด", "ไม่สามารถเชื่อมต่อ Game Memory Scanner ได้")
            return

        weapon_ptr = self._find_weapon_ptr(controller.game_ctx, controller.shared_state)
        if not weapon_ptr or not mul.is_valid_ptr(weapon_ptr):
            QMessageBox.warning(parent_widget or controller, "ข้อผิดพลาด", "ไม่พบ Weapon Pointer จากเกม กรุณาเข้า Test Drive ก่อนกดบันทึก")
            return

        cur_cand = controller.split_widget.get_selected_candidate() if hasattr(controller, "split_widget") else None
        speed_off = cur_cand.get("speed_off", 0x2118) if cur_cand else 0x2118
        mass_off = cur_cand.get("mass_off", 0x2124) if cur_cand else 0x2124
        caliber_off = cur_cand.get("caliber_off", 0x2128) if cur_cand else 0x2128
        cx_off = cur_cand.get("cx_off", 0x212C) if cur_cand else 0x212C
        dist_off = cur_cand.get("max_dist_off", 0x2130) if cur_cand else 0x2130

        raw_sp = scanner.read_mem(weapon_ptr + speed_off, 4)
        raw_mass = scanner.read_mem(weapon_ptr + mass_off, 4)
        raw_cal = scanner.read_mem(weapon_ptr + caliber_off, 4)
        raw_cx = scanner.read_mem(weapon_ptr + cx_off, 4)
        raw_dist = scanner.read_mem(weapon_ptr + dist_off, 4)

        if not raw_sp or not raw_mass or not raw_cal:
            QMessageBox.warning(parent_widget or controller, "ข้อผิดพลาด", "ไม่สามารถอ่านข้อมูล Ballistics สดจากอาวุธในเกมได้")
            return

        live_sp = struct.unpack("<f", raw_sp)[0]
        live_mass = struct.unpack("<f", raw_mass)[0]
        live_cal = struct.unpack("<f", raw_cal)[0]
        live_cx = struct.unpack("<f", raw_cx)[0] if raw_cx else 0.35
        live_dist = struct.unpack("<f", raw_dist)[0] if raw_dist else 8000.0

        if not (100.0 <= live_sp <= 3000.0) or not (0.004 <= live_cal <= 0.300):
            QMessageBox.warning(parent_widget or controller, "ข้อผิดพลาด", f"ค่าที่อ่านได้ไม่อยู่ในช่วงฟิสิกส์กระสุนจริง: Speed={live_sp:.1f} m/s, Caliber={live_cal*1000:.1f} mm")
            return

        vname = controller.game_ctx.current_unit_name or "UnknownUnit"
        vtype = controller.game_ctx.current_unit_type or "ground"

        # กล่องยืนยันก่อนบันทึก
        confirm_msg = (
            f"ต้องการบันทึกข้อมูล Ballistics สดของ '{vname}' ลงใน Snapshot Database ใช่หรือไม่?\n\n"
            f"🎯 รายละเอียดขีปนาวุธที่ตรวจพบ:\n"
            f"• ความเร็วต้น (Speed): {live_sp:.1f} m/s\n"
            f"• ขนาดกระสุน (Caliber): {live_cal*1000:.1f} mm ({live_cal:.4f} m)\n"
            f"• มวลกระสุน (Mass): {live_mass:.2f} kg\n"
            f"• สัมประสิทธิ์แรงต้าน (Cx): {live_cx:.4f}\n"
            f"• ระยะยิงสูงสุด (Max Dist): {live_dist:.0f} m\n\n"
            "ข้อมูลนี้จะถูกนำไปใช้อ้างอิงเปรียบเทียบในหน้านี้ทันที"
        )
        ret = QMessageBox.question(
            parent_widget or controller,
            "ยืนยันการบันทึก Ballistics Snapshot (Add Snap)",
            confirm_msg,
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes
        )
        if ret != QMessageBox.Yes:
            return

        ballistics_dict = {
            "speed": round(float(live_sp), 2),
            "mass": round(float(live_mass), 3),
            "caliber": round(float(live_cal), 4),
            "cx": round(float(live_cx), 4),
            "max_distance": round(float(live_dist), 1),
        }

        all_snaps = controller.snapshot_db.get_all_snapshots()
        norm_vname = _normalize_name(vname)
        matching_snaps = [s for s in all_snaps if _normalize_name(s.get("vehicle_name")) == norm_vname or norm_vname in _normalize_name(s.get("vehicle_name"))]

        if matching_snaps:
            # อัปเดตทุก snapshot ของยูนิตนี้ให้มี ballistics ตรงกัน
            for s in matching_snaps:
                data_dict = s.get("data", {})
                data_dict["ballistics"] = ballistics_dict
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
                "bbox": {"units": []},
                "ballistics": ballistics_dict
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
            f"บันทึกข้อมูล Ballistics สำหรับยูนิต '{vname}' ลงใน Snapshot '{saved_name}' เรียบร้อยแล้ว!"
        )
        controller._load_step(4)

    def build_custom_widget(self, parent_widget, controller=None):
        widget = QWidget(parent_widget)
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(0, 5, 0, 5)

        lbl_status = QLabel(widget)
        btn_add_snap = QPushButton("➕ Add Snap (บันทึก Ballistics จากปืนในเกม)", widget)
        btn_add_snap.setStyleSheet("background-color: #E65100; color: white; font-weight: bold; padding: 6px 16px; border-radius: 4px;")

        # ตรวจสอบ snapshot ปัจจุบัน
        has_ballistics = False
        snap_info_text = ""
        if controller and controller.snapshot_db:
            cur_name = controller.game_ctx.current_unit_name
            snaps = controller.snapshot_db.get_all_snapshots()
            target_snap = _find_target_snapshot(snaps, cur_name)

            if target_snap:
                bdata = target_snap.get("data", {}).get("ballistics", {})
                if bdata and "speed" in bdata:
                    has_ballistics = True
                    snap_info_text = f"'{target_snap.get('vehicle_name')}' (Speed: {bdata.get('speed', 0):.1f} m/s, Caliber: {bdata.get('caliber', 0)*1000:.1f} mm)"

        if has_ballistics:
            lbl_status.setText(f"🟢 มี Ballistics Snapshot ในระบบ: {snap_info_text}")
            lbl_status.setStyleSheet("color: #98C379; font-weight: bold; font-size: 13px;")
            btn_add_snap.setText("🔄 Update / Re-snap Ballistics")
            btn_add_snap.setStyleSheet("background-color: #2E7D32; color: white; font-weight: bold; padding: 6px 16px; border-radius: 4px;")
        else:
            lbl_status.setText("⚠️ ยังไม่มี Ballistics Snapshot ในระบบ — กดปุ่มเพื่อเพิ่ม Snap")
            lbl_status.setStyleSheet("color: #E5C07B; font-weight: bold; font-size: 13px;")
            btn_add_snap.setText("➕ Add Snap (บันทึก Ballistics จากปืนในเกม)")
            btn_add_snap.setStyleSheet("background-color: #E65100; color: white; font-weight: bold; padding: 6px 16px; border-radius: 4px;")

        btn_add_snap.clicked.connect(lambda: self.capture_snapshot_from_step(controller, widget))

        layout.addWidget(lbl_status)
        layout.addStretch()
        layout.addWidget(btn_add_snap)
        return widget

    def export_offsets(self, selected_candidate, shared_state) -> dict[str, int]:
        cand = selected_candidate or {}
        return {
            "OFF_WEAPON_PTR": mul.OFF_WEAPON_PTR,
            "BALLISTIC_STRUCT_BASE_OFF": cand.get("base_off", 0x2120),
            "BALLISTIC_SPEED_OFF": cand.get("speed_off", 0x2118),
            "BALLISTIC_MASS_OFF": cand.get("mass_off", 0x2124),
            "BALLISTIC_CALIBER_OFF": cand.get("caliber_off", 0x2128),
            "BALLISTIC_CX_OFF": cand.get("cx_off", 0x212C),
            "BALLISTIC_MAX_DISTANCE_OFF": cand.get("max_dist_off", 0x2130),
        }

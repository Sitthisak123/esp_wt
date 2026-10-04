import struct
import math
import time
from PyQt5.QtWidgets import QWidget, QHBoxLayout, QVBoxLayout, QLabel, QPushButton, QFrame, QProgressBar, QMessageBox
from PyQt5.QtCore import Qt, QTimer
from tools.offset_repair.core.base_module import BaseStepModule
from tools.offset_repair.core.snapshot_db import is_unit_matched
import src.utils.mul as mul


class StepAirMovementsModule(BaseStepModule):
    """
    Step 8: getAirMovements (สแกน Movement & ยืนยันความเร็วเครื่องบินบน GUI)
    ตรวจสอบ OFF_AIR_MOVEMENT และ OFF_AIR_VEL แบบสดบนหน้าต่างหลัก
    แสดงเวกเตอร์ความเร็ว (Air Velocity Vector) และความเร็ว km/h แบบ Real-time
    """
    def __init__(self):
        super().__init__(
            step_id="get_air_movements",
            step_index=8,
            step_title="8. getAirMovements (สแกน Movement & ยืนยันความเร็วเครื่องบินบน GUI)",
            step_desc="ค้นหาและยืนยัน OFF_AIR_MOVEMENT และ OFF_AIR_VEL พร้อมตรวจสอบเวกเตอร์ความเร็ว (Air Velocity) สดบนหน้าต่างหลัก"
        )
        self.preflight_instructions = (
            "📌 ข้อกำหนดก่อนเริ่มสแกน:\n"
            "1. เข้า Test Drive ด้วยเครื่องบินหรือเฮลิคอปเตอร์ (Air Unit)\n"
            "2. บินบนท้องฟ้า หรือเร่งเครื่องยนต์บนรันเวย์ เพื่อทดสอบการอ่านเวกเตอร์ความเร็ว (Air Velocity)\n"
            "3. ระบบจะตรวจสอบความเร็วแบบสดบนหน้าต่างหลักและยืนยันผลเมื่ออ่านค่าพิกัดความเร็วถูกต้องสมบูรณ์"
        )
        self.is_verified = False
        self.verified_message = ""
        self.live_speed_kmh = 0.0
        self.live_vel = (0.0, 0.0, 0.0)

    def check_preflight(self, game_ctx, snapshot_db) -> tuple[bool, str]:
        ok, msg = super().check_preflight(game_ctx, snapshot_db)
        if not ok:
            return False, msg

        if not game_ctx.my_unit_ptr:
            return False, "ยังไม่พบ Player Unit ใน Memory (กรุณาเกิดตัวใน Test Drive)"

        cur_type = (game_ctx.current_unit_type or "").lower()
        if cur_type != "air":
            return False, f"⚠️ ยูนิตปัจจุบัน '{game_ctx.current_unit_name}' ไม่ใช่เครื่องบิน (ต้องการ Air Unit)"

        cur_name = game_ctx.current_unit_name
        binded_unit = snapshot_db.get_binded_unit()
        matched_snap = snapshot_db.get_binded_snapshot()

        if not matched_snap:
            return False, f"⚠️ ยูนิตที่ผูกไว้ '{binded_unit or cur_name}' ยังไม่มี Snapshot ในระบบ"

        return True, f"พร้อมทดสอบ Air Movements สำหรับเครื่องบิน '{cur_name}'"

    def scan(self, game_ctx, snapshot_db, shared_state) -> list[dict]:
        scanner = game_ctx.scanner
        my_unit = game_ctx.my_unit_ptr or shared_state.get("my_unit_ptr", 0)

        candidates = []
        tested_pairs = set()

        # รายการ Pointer ที่ใช้เก็บ Air Movement Kinematics ใน Dagor Engine
        # 1. Player Air Unit Kinematics (High Precision 47.5Hz): 0x0D48 หรือ 0x0D50 -> vel at 0x0068 (Double)
        # 2. Target/Bot Air Movement: 0x0018 -> vel at 0x0318 (Float)
        # 3. High-Tick Movement: 0x20F0 -> vel at 0x07C0 (Float)
        check_configs = [
            {"mov_off": 0x0D48, "vel_off": 0x0068, "fmt": "ddd", "label": "MyAir Kinematics 47.5Hz (0x0D48 -> 0x0068 Double)"},
            {"mov_off": 0x0D50, "vel_off": 0x0068, "fmt": "ddd", "label": "MyAir Alternate Kinematics (0x0D50 -> 0x0068 Double)"},
            {"mov_off": 0x0018, "vel_off": 0x0318, "fmt": "fff", "label": "Air Net Kinematics (0x0018 -> 0x0318 Float)"},
            {"mov_off": 0x20F0, "vel_off": 0x07C0, "fmt": "fff", "label": "Air High-Tick Kinematics (0x20F0 -> 0x07C0 Float)"},
            {"mov_off": 0x0D30, "vel_off": 0x0068, "fmt": "ddd", "label": "Air Ptr 0x0D30 -> 0x0068 Double"},
        ]

        if scanner and my_unit:
            for cfg in check_configs:
                mov_off = cfg["mov_off"]
                vel_off = cfg["vel_off"]
                fmt = cfg["fmt"]
                lbl = cfg["label"]

                pair_key = (mov_off, vel_off)
                if pair_key in tested_pairs:
                    continue
                tested_pairs.add(pair_key)

                raw_m = scanner.read_mem(my_unit + mov_off, 8)
                if not raw_m or len(raw_m) != 8:
                    continue

                mov_ptr = struct.unpack("<Q", raw_m)[0]
                if not mul.is_valid_ptr(mov_ptr):
                    continue

                # ตรวจสอบอ่าน Velocity
                byte_len = 24 if fmt == "ddd" else 12
                raw_v = scanner.read_mem(mov_ptr + vel_off, byte_len)
                if not raw_v or len(raw_v) < byte_len:
                    continue

                vals = struct.unpack(f"<{fmt}", raw_v[:byte_len])
                vx, vy, vz = vals[0], vals[1], vals[2]

                if all(math.isfinite(v) and abs(v) < 2500.0 for v in (vx, vy, vz)):
                    speed_ms = math.sqrt(vx * vx + vy * vy + vz * vz)
                    speed_kmh = speed_ms * 3.6

                    score = 90.0
                    if mov_off in (0x0D48, 0x0D50) and vel_off == 0x0068:
                        score = 100.0
                    elif mov_off == 0x0018:
                        score = 92.0

                    candidates.append({
                        "offset": mov_off,
                        "label": lbl,
                        "score": score,
                        "is_default": (score == 100.0),
                        "air_mov_off": mov_off,
                        "air_vel_off": vel_off,
                        "mov_ptr": mov_ptr,
                        "fmt": fmt,
                        "speed_kmh": speed_kmh,
                        "vel": (vx, vy, vz)
                    })

        # เรียงลำดับคะแนน
        candidates.sort(key=lambda c: (c.get("score", 0), c.get("is_default", False)), reverse=True)
        if candidates and not any(c.get("is_default") for c in candidates):
            candidates[0]["is_default"] = True

        self.candidates = candidates
        return candidates

    def compare(self, game_ctx, snapshot_db, selected_candidate, shared_state) -> list[dict]:
        diffs = []
        scanner = game_ctx.scanner
        my_unit = game_ctx.my_unit_ptr

        cand = selected_candidate or (self.candidates[0] if self.candidates else {})
        mov_off = cand.get("air_mov_off", 0x0D48)
        vel_off = cand.get("air_vel_off", 0x0068)
        fmt = cand.get("fmt", "ddd")

        mov_ptr = 0
        vel_str = "N/A"
        speed_kmh = 0.0

        if scanner and my_unit:
            raw_m = scanner.read_mem(my_unit + mov_off, 8)
            if raw_m and len(raw_m) == 8:
                mov_ptr = struct.unpack("<Q", raw_m)[0]

            if mul.is_valid_ptr(mov_ptr):
                byte_len = 24 if fmt == "ddd" else 12
                raw_v = scanner.read_mem(mov_ptr + vel_off, byte_len)
                if raw_v and len(raw_v) >= byte_len:
                    vals = struct.unpack(f"<{fmt}", raw_v[:byte_len])
                    vx, vy, vz = vals[0], vals[1], vals[2]
                    if all(math.isfinite(v) and abs(v) < 2500.0 for v in (vx, vy, vz)):
                        speed_kmh = math.sqrt(vx * vx + vy * vy + vz * vz) * 3.6
                        vel_str = f"({vx:.1f}, {vy:.1f}, {vz:.1f}) | {speed_kmh:.1f} km/h"
                        self.live_speed_kmh = speed_kmh
                        self.live_vel = (vx, vy, vz)

        # 1. Air Movement Pointer
        diffs.append({
            "field": f"Air Movement Pointer ({hex(mov_off)})",
            "live_val": hex(mov_ptr) if mov_ptr else "Null",
            "snap_val": "Valid Heap Pointer",
            "status": "match" if mul.is_valid_ptr(mov_ptr) else "warn",
            "notes": "โครงสร้างจลนศาสตร์การบินของเครื่องบิน"
        })

        # 2. Air Velocity Vector
        diffs.append({
            "field": f"Air Velocity Vector ({hex(vel_off)})",
            "live_val": vel_str,
            "snap_val": "Finite Vec3 Velocity",
            "status": "match" if vel_str != "N/A" else "warn",
            "notes": f"เวกเตอร์ความเร็วเครื่องบิน ({fmt.upper()} format)"
        })

        # 3. Flight Speed
        status_speed = "จอดนิ่งบนรันเวย์" if speed_kmh < 5.0 else ("กำลังเร่งเครื่อง" if speed_kmh < 150.0 else "กำลังบินบนท้องฟ้า ✈️")
        diffs.append({
            "field": "Flight Dynamics State",
            "live_val": f"{speed_kmh:.1f} km/h — {status_speed}",
            "snap_val": "Live Flight Telemetry",
            "status": "match" if mul.is_valid_ptr(mov_ptr) else "warn",
            "notes": "สถานะการบินแบบ Real-time บน GUI หลัก"
        })

        self.comparison_data = diffs
        return diffs

    def verify(self, game_ctx, selected_candidate, shared_state) -> tuple[bool, str]:
        if not selected_candidate:
            return False, "ยังไม่ได้เลือก Candidate"

        scanner = game_ctx.scanner
        my_unit = game_ctx.my_unit_ptr
        if not scanner or not my_unit:
            return False, "ไม่พบ Player Unit ใน Memory"

        cand = selected_candidate
        mov_off = cand.get("air_mov_off", 0x0D48)
        vel_off = cand.get("air_vel_off", 0x0068)
        fmt = cand.get("fmt", "ddd")

        raw_m = scanner.read_mem(my_unit + mov_off, 8)
        if not raw_m or len(raw_m) != 8:
            return False, f"อ่าน Pointer ที่ {hex(mov_off)} ล้มเหลว"

        mov_ptr = struct.unpack("<Q", raw_m)[0]
        if not mul.is_valid_ptr(mov_ptr):
            return False, f"Pointer {hex(mov_ptr)} ไม่ถูกต้อง"

        byte_len = 24 if fmt == "ddd" else 12
        raw_v = scanner.read_mem(mov_ptr + vel_off, byte_len)
        if not raw_v or len(raw_v) < byte_len:
            return False, f"อ่าน Velocity ที่ {hex(vel_off)} ล้มเหลว"

        vals = struct.unpack(f"<{fmt}", raw_v[:byte_len])
        vx, vy, vz = vals[0], vals[1], vals[2]
        if not all(math.isfinite(v) and abs(v) < 2500.0 for v in (vx, vy, vz)):
            return False, "เวกเตอร์ความเร็วไม่อยู่ในช่วงที่สมเหตุสมผล"

        spd = math.sqrt(vx * vx + vy * vy + vz * vz) * 3.6
        self.is_verified = True
        return True, f"ยืนยัน Air Movements สำเร็จ: Ptr={hex(mov_off)}, Vel={hex(vel_off)} ({spd:.1f} km/h)"

    def export_offsets(self, selected_candidate, shared_state) -> dict[str, int]:
        cand = selected_candidate or {}
        return {
            "OFF_AIR_MOVEMENT": cand.get("air_mov_off", mul.OFF_AIR_MOVEMENT),
            "OFF_AIR_VEL": cand.get("air_vel_off", mul.OFF_AIR_VEL),
            "OFF_MY_AIR_MOVEMENT": cand.get("air_mov_off", mul.OFF_MY_AIR_MOVEMENT),
            "OFF_MY_AIR_VEL": cand.get("air_vel_off", mul.OFF_MY_AIR_VEL),
        }

    def build_custom_widget(self, parent_widget, controller=None):
        widget = QWidget(parent_widget)
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(8)

        # การ์ดแสดงผล Live Flight Telemetry บน GUI หลัก
        telemetry_card = QFrame(widget)
        telemetry_card.setStyleSheet("background-color: #1A1D23; border: 1px solid #3E4451; border-radius: 8px; padding: 10px;")
        card_lay = QVBoxLayout(telemetry_card)
        card_lay.setContentsMargins(14, 10, 14, 10)
        card_lay.setSpacing(6)

        # Header Row
        h_row = QHBoxLayout()
        lbl_card_title = QLabel("✈️ LIVE FLIGHT TELEMETRY & KINEMATICS MONITOR", telemetry_card)
        lbl_card_title.setStyleSheet("color: #61AFEF; font-size: 13px; font-weight: bold; border: none; background: transparent;")
        h_row.addWidget(lbl_card_title)
        h_row.addStretch()

        self.lbl_flight_mode = QLabel("🟢 สถานะ: กำลังเชื่อมต่อ...", telemetry_card)
        self.lbl_flight_mode.setStyleSheet("color: #98C379; font-weight: bold; font-size: 11px; border: none; background: transparent;")
        h_row.addWidget(self.lbl_flight_mode)
        card_lay.addLayout(h_row)

        # Telemetry Data Details
        self.lbl_vel_data = QLabel("⚡ เวกเตอร์ความเร็ว (Air Velocity): กำลังอ่านข้อมูล...", telemetry_card)
        self.lbl_vel_data.setStyleSheet("font-family: Consolas, monospace; font-size: 12px; color: #ABB2BF; border: none; background: transparent;")
        card_lay.addWidget(self.lbl_vel_data)

        # Speed Progress Meter
        self.prog_speed = QProgressBar(telemetry_card)
        self.prog_speed.setRange(0, 1200) # 0 ถึง 1200 km/h
        self.prog_speed.setValue(0)
        self.prog_speed.setFixedHeight(12)
        self.prog_speed.setTextVisible(False)
        self.prog_speed.setStyleSheet("""
            QProgressBar {
                background-color: #21252B;
                border: 1px solid #3E4451;
                border-radius: 4px;
            }
            QProgressBar::chunk {
                background-color: #61AFEF;
                border-radius: 3px;
            }
        """)
        card_lay.addWidget(self.prog_speed)

        layout.addWidget(telemetry_card)

        # Action Buttons Row
        btn_row = QHBoxLayout()
        self.btn_live_verify = QPushButton("⚡ ตรวจสอบความเสถียรความเร็ว (Verify Air Velocity)", widget)
        self.btn_live_verify.setCursor(Qt.PointingHandCursor)
        self.btn_live_verify.setStyleSheet("background-color: #1976D2; color: white; font-weight: bold; padding: 7px 18px; border-radius: 4px;")
        self.btn_live_verify.clicked.connect(lambda: self._on_verify_live_clicked(controller, widget))
        btn_row.addStretch()
        btn_row.addWidget(self.btn_live_verify)
        layout.addLayout(btn_row)

        # Timer อัปเดตข้อมูลสดบน GUI (10 Hz)
        self.live_timer = QTimer(widget)
        self.live_timer.timeout.connect(lambda: self._update_live_telemetry(controller))
        self.live_timer.start(100)

        return widget

    def _update_live_telemetry(self, controller):
        if not controller or not controller.game_ctx:
            return

        game_ctx = controller.game_ctx
        scanner = game_ctx.scanner
        my_unit = game_ctx.my_unit_ptr

        cand = self.selected_candidate or (self.candidates[0] if self.candidates else {})
        mov_off = cand.get("air_mov_off", 0x0D48)
        vel_off = cand.get("air_vel_off", 0x0068)
        fmt = cand.get("fmt", "ddd")

        if not scanner or not my_unit:
            self.lbl_flight_mode.setText("⚠️ ไม่พบยูนิตใน Memory")
            return

        raw_m = scanner.read_mem(my_unit + mov_off, 8)
        if not raw_m or len(raw_m) != 8:
            return

        mov_ptr = struct.unpack("<Q", raw_m)[0]
        if not mul.is_valid_ptr(mov_ptr):
            self.lbl_flight_mode.setText(f"⚠️ Pointer {hex(mov_off)} ไม่ถูกต้อง")
            return

        byte_len = 24 if fmt == "ddd" else 12
        raw_v = scanner.read_mem(mov_ptr + vel_off, byte_len)
        if raw_v and len(raw_v) >= byte_len:
            vals = struct.unpack(f"<{fmt}", raw_v[:byte_len])
            vx, vy, vz = vals[0], vals[1], vals[2]
            if all(math.isfinite(v) and abs(v) < 2500.0 for v in (vx, vy, vz)):
                speed_kmh = math.sqrt(vx * vx + vy * vy + vz * vz) * 3.6
                self.live_speed_kmh = speed_kmh
                self.live_vel = (vx, vy, vz)

                self.prog_speed.setValue(min(1200, int(speed_kmh)))
                self.lbl_vel_data.setText(
                    f"⚡ ความเร็ว: {speed_kmh:.1f} km/h | เวกเตอร์: ({vx:.1f}, {vy:.1f}, {vz:.1f}) m/s | Ptr: {hex(mov_ptr)}"
                )

                if speed_kmh < 5.0:
                    self.lbl_flight_mode.setText("🟢 จอดนิ่งบนรันเวย์ (Ready to Taxi/Takeoff)")
                    self.lbl_flight_mode.setStyleSheet("color: #E5C07B; font-weight: bold; border: none; background: transparent;")
                    self.prog_speed.setStyleSheet("QProgressBar::chunk { background-color: #E5C07B; border-radius: 3px; }")
                elif speed_kmh < 150.0:
                    self.lbl_flight_mode.setText("⚡ กำลังเร่งเครื่อง (Accelerating)")
                    self.lbl_flight_mode.setStyleSheet("color: #61AFEF; font-weight: bold; border: none; background: transparent;")
                    self.prog_speed.setStyleSheet("QProgressBar::chunk { background-color: #61AFEF; border-radius: 3px; }")
                else:
                    self.lbl_flight_mode.setText("✈️ กำลังบินบนท้องฟ้า (In Flight)")
                    self.lbl_flight_mode.setStyleSheet("color: #98C379; font-weight: bold; border: none; background: transparent;")
                    self.prog_speed.setStyleSheet("QProgressBar::chunk { background-color: #98C379; border-radius: 3px; }")

    def _on_verify_live_clicked(self, controller, widget):
        cand = self.selected_candidate or (self.candidates[0] if self.candidates else {})
        ok, msg = self.verify(controller.game_ctx, cand, controller.shared_state)
        if ok:
            self.is_verified = True
            controller.step_completed[7] = True
            controller.step_failed[7] = False
            controller.max_unlocked_step = max(controller.max_unlocked_step, 8)
            controller.btn_next.setEnabled(True)
            controller.lbl_preflight_banner.setText(f"✅ {msg}")
            controller.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            controller._update_navbar_appearance()
            QMessageBox.information(widget, "สำเร็จ", f"{msg}\n\nปลดล็อกขั้นตอนที่ 9 (getTickrate) เรียบร้อยแล้ว!")
        else:
            QMessageBox.warning(widget, "ยังไม่ผ่าน", f"ไม่สามารถ Verify Air Velocity ได้:\n{msg}")

    def capture_snapshot_from_step(self, controller, parent_widget=None):
        """บันทึก Air Movement ลง Snapshot โดยทำ Smart Merge กับ Snapshot เดิม"""
        if not controller or not controller.game_ctx:
            return
        game_ctx = controller.game_ctx
        game_ctx.refresh(force=True)
        scanner = game_ctx.scanner
        my_unit = game_ctx.my_unit_ptr
        vname = game_ctx.current_unit_name or "Unknown"
        vtype = game_ctx.current_unit_type or "air"

        if not scanner or not my_unit:
            QMessageBox.warning(parent_widget or controller, "ข้อผิดพลาด", "ไม่สามารถเชื่อมต่อ Game Memory Scanner หรือไม่พบ Player Unit")
            return

        cand = self.selected_candidate or (self.candidates[0] if self.candidates else {})
        mov_off = cand.get("air_mov_off", 0x0D48)
        vel_off = cand.get("air_vel_off", 0x0068)
        fmt = cand.get("fmt", "ddd")

        mov_ptr = 0
        raw_m = scanner.read_mem(my_unit + mov_off, 8)
        if raw_m and len(raw_m) == 8:
            mov_ptr = struct.unpack("<Q", raw_m)[0]

        if not mul.is_valid_ptr(mov_ptr):
            QMessageBox.warning(parent_widget or controller, "ข้อผิดพลาด", f"Air Movement Pointer ไม่ถูกต้อง @ my_unit+{hex(mov_off)}")
            return

        byte_len = 24 if fmt == "ddd" else 12
        raw_v = scanner.read_mem(mov_ptr + vel_off, byte_len)
        if not raw_v or len(raw_v) < byte_len:
            QMessageBox.warning(parent_widget or controller, "ข้อผิดพลาด", f"ไม่สามารถอ่าน Air Velocity จาก Pointer ได้")
            return

        vals = struct.unpack(f"<{fmt}", raw_v[:byte_len])
        vx, vy, vz = vals[0], vals[1], vals[2]
        spd = math.sqrt(vx * vx + vy * vy + vz * vz) * 3.6

        air_mov_dict = {
            "air_mov_off": mov_off,
            "air_vel_off": vel_off,
            "fmt": fmt,
            "vel": [round(float(vx), 3), round(float(vy), 3), round(float(vz), 3)],
            "speed_kmh": round(float(spd), 2),
            "captured_at": time.time(),
        }

        all_snaps = controller.snapshot_db.get_all_snapshots()
        matching_snaps = [s for s in all_snaps if is_unit_matched(s.get("vehicle_name", ""), vname)]

        if matching_snaps:
            for s in matching_snaps:
                data_dict = s.get("data", {})
                data_dict["air_mov"] = air_mov_dict
                controller.snapshot_db.save_snapshot(
                    name=s["name"],
                    vehicle_name=s["vehicle_name"],
                    vehicle_type=s["vehicle_type"],
                    data_dict=data_dict
                )
            saved_name = matching_snaps[-1]["name"]
        else:
            saved_name = f"AirSnapshot_{vname}_{len(all_snaps) + 1}"
            data_dict = {
                "my_unit": {"short_name": vname, "unit_id": 1, "state": 0, "team": 1, "unit_type": "air"},
                "air_mov": air_mov_dict,
                "captured_at": time.time(),
            }
            controller.snapshot_db.save_snapshot(
                name=saved_name,
                vehicle_name=vname,
                vehicle_type=vtype,
                data_dict=data_dict
            )

        controller.snapshot_db.set_binded_unit(vname)
        if hasattr(controller, "_refresh_snapshots_table"):
            controller._refresh_snapshots_table()
        if hasattr(controller, "_refresh_unit_binding_ui"):
            controller._refresh_unit_binding_ui(reload_step=False)

        self.is_verified = True
        controller._load_step(7)

        QMessageBox.information(
            parent_widget or controller,
            "สำเร็จ",
            f"บันทึก Air Movement Snapshot ลงใน '{saved_name}' สำหรับยูนิต '{vname}' เรียบร้อยแล้ว!\n\n"
            f"• ความเร็ว: {spd:.1f} km/h\n"
            f"• เวกเตอร์: ({vx:.1f}, {vy:.1f}, {vz:.1f})"
        )

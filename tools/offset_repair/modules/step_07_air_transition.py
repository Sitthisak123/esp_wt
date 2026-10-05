import struct
import math
import time
from PyQt5.QtWidgets import (
    QWidget, QHBoxLayout, QVBoxLayout, QLabel, QPushButton, QMessageBox, QFrame, QGridLayout
)
from PyQt5.QtCore import Qt, QTimer
from tools.offset_repair.core.base_module import BaseStepModule
from tools.offset_repair.core.snapshot_db import is_unit_matched
import src.utils.mul as mul


class StepAirTransitionModule(BaseStepModule):
    """
    Step 7: เปลี่ยนพาหนะเป็นเครื่องบิน (Air Unit Transition & Bind)
    Dashboard สำหรับสลับพาหนะจากรถถังเป็นเครื่องบินในโหมด Test Drive
    พร้อมตรวจจับยูนิตประเภท Air อัตโนมัติ และปุ่มบันทึก Snapshot ผูกยูนิต
    """
    def __init__(self):
        super().__init__(
            step_id="air_unit_transition",
            step_index=7,
            step_title="7. เปลี่ยนพาหนะเป็นเครื่องบิน (Air Unit Transition & Bind)",
            step_desc="สลับพาหนะจากรถถังเป็นเครื่องบิน/เฮลิคอปเตอร์ใน Test Drive พร้อมบันทึก Air Snapshot และผูกยูนิต (Binding)"
        )
        self.preflight_instructions = (
            "📌 ขั้นตอนการเปลี่ยนพาหนะ:\n"
            "1. กด ESC ออกจาก Test Drive รถถัง กลับสู่หน้า Hangar ในเกม War Thunder\n"
            "2. เลือกเครื่องบินหรือเฮลิคอปเตอร์ แล้วเข้าสู่โหมด Test Drive (ซ้อมรบ)\n"
            "3. เมื่อเกิดตัวเป็นเครื่องบินแล้ว ให้กดปุ่ม [➕ บันทึก Air Snapshot & ผูกยูนิต] ด้านล่างเพื่อเริ่มขั้นตอนการบิน"
        )
        self.is_verified = False
        self.verified_message = ""

    def check_preflight(self, game_ctx, snapshot_db) -> tuple[bool, str]:
        if not game_ctx.is_connected or not game_ctx.my_unit_ptr:
            return False, "ยังไม่พบ Player Unit ใน Memory (กรุณาเกิดตัวในโหมด Test Drive)"

        cur_type = (game_ctx.current_unit_type or "").lower()
        cur_name = game_ctx.current_unit_name or "Unknown"

        if cur_type != "air":
            return False, f"⚠️ ปัจจุบันตรวจพบรถถัง ('{cur_name}') — กรุณากลับหน้า Hangar แล้วเข้า Test Drive ด้วยเครื่องบิน"

        return True, f"✈️ ตรวจพบเครื่องบินพร้อมใช้งาน: '{cur_name}'"

    def scan(self, game_ctx, snapshot_db, shared_state) -> list[dict]:
        # สเต็ปนี้เป็นการเปลี่ยนและผูกยูนิต จึงไม่ต้องสแกนหา Candidate Offset ในตาราง
        self.candidates = []
        return []

    def compare(self, game_ctx, snapshot_db, selected_candidate, shared_state) -> list[dict]:
        self.comparison_data = []
        return []

    def verify(self, game_ctx, selected_candidate, shared_state) -> tuple[bool, str]:
        if not self.is_verified:
            cur_type = (game_ctx.current_unit_type or "").lower()
            if cur_type != "air":
                return False, "ยังไม่พบเครื่องบินในเกม กรุณาเข้า Test Drive ด้วยเครื่องบิน"
            return False, "กรุณากดปุ่ม [➕ บันทึก Air Snapshot & ผูกยูนิต] ด้านล่าง เพื่อยืนยันและสลับการผูกยูนิต"
        return True, self.verified_message or "ยืนยันและผูกยูนิตเครื่องบินสำเร็จ!"

    def export_offsets(self, selected_candidate, shared_state) -> dict[str, int]:
        return {
            "OFF_UNIT_TYPE": mul.OFF_UNIT_TYPE,
        }

    def capture_air_snapshot(self, controller, widget):
        if not controller or not controller.game_ctx:
            return

        game_ctx = controller.game_ctx
        game_ctx.refresh(force=True)
        scanner = game_ctx.scanner
        my_unit = game_ctx.my_unit_ptr

        if not scanner or not my_unit:
            QMessageBox.warning(widget, "ข้อผิดพลาด", "ไม่พบ Player Unit ใน Memory กรุณาเกิดตัวใน Test Drive ก่อน")
            return

        cur_type = (game_ctx.current_unit_type or "").lower()
        vname = game_ctx.current_unit_name or "AirUnit"

        if cur_type != "air":
            QMessageBox.warning(
                widget,
                "ยังไม่ใช่เครื่องบิน",
                f"ยูนิตในเกมปัจจุบันคือ '{vname}' ซึ่งเป็นรถถัง (Ground Unit)\n\n"
                f"กรุณากลับไปที่หน้า Hangar แล้วเลือกเครื่องบินหรือเฮลิคอปเตอร์เข้าโหมด Test Drive ก่อนกดบันทึก"
            )
            return

        pos = mul.get_unit_pos(scanner, my_unit)
        bmin, bmax = mul.get_unit_bbox(scanner, my_unit)

        # เก็บข้อมูล all_units จากฉากสดในแมพ
        cgame = game_ctx.cgame_ptr
        live_units_sample = []
        if cgame and scanner:
            raw_units = mul.get_all_units(scanner, cgame)
            air_u = [u for u in raw_units if u[1]]
            gnd_u = [u for u in raw_units if not u[1]]
            air_u = [u for u in air_u if u[0] != my_unit]
            gnd_u = [u for u in gnd_u if u[0] != my_unit]
            air_u.insert(0, (my_unit, True))
            for u_ptr, is_air in (air_u + gnd_u):
                dna = mul.get_unit_detailed_dna(scanner, u_ptr) or {}
                raw_id = scanner.read_mem(u_ptr + mul.OFF_UNIT_ID, 2)
                uid = struct.unpack("<H", raw_id)[0] if raw_id else 0
                raw_state = scanner.read_mem(u_ptr + mul.OFF_UNIT_STATE, 2)
                ustate = struct.unpack("<H", raw_state)[0] if raw_state else 0
                raw_team = scanner.read_mem(u_ptr + mul.OFF_UNIT_TEAM, 1)
                uteam = raw_team[0] if raw_team else 0
                u_pos = mul.get_unit_pos(scanner, u_ptr)
                pos_list = [round(u_pos[0], 2), round(u_pos[1], 2), round(u_pos[2], 2)] if u_pos else [0, 0, 0]
                is_p = (u_ptr == my_unit)
                live_units_sample.append({
                    "short_name": dna.get("short_name") or ("Player_Air" if is_p else f"Unit_{len(live_units_sample)+1}"),
                    "unit_id": uid,
                    "state": ustate,
                    "team": uteam,
                    "pos": pos_list,
                    "is_air": is_air,
                    "is_ground": not is_air,
                    "is_player": is_p,
                    "ptr": u_ptr
                })

        # บันทึกลง Snapshot Database
        all_snaps = controller.snapshot_db.get_all_snapshots()
        matching_snaps = [s for s in all_snaps if is_unit_matched(s.get("vehicle_name", ""), vname)]

        if matching_snaps:
            for s in matching_snaps:
                data_dict = s.get("data", {})
                data_dict["my_unit"] = {"short_name": vname, "unit_id": 1, "state": 0, "team": 1, "unit_type": "air", "is_air": True}
                data_dict["pos"] = pos
                data_dict["bbox_min"] = bmin
                data_dict["bbox_max"] = bmax
                data_dict["unit_type"] = "air"
                data_dict["captured_at"] = time.time()
                if live_units_sample:
                    data_dict["all_units"] = live_units_sample
                controller.snapshot_db.save_snapshot(
                    name=s["name"],
                    vehicle_name=s["vehicle_name"],
                    vehicle_type="air",
                    data_dict=data_dict
                )
            saved_name = matching_snaps[-1]["name"]
        else:
            saved_name = f"AirSnapshot_{vname}_{len(all_snaps) + 1}"
            dim = [float(bmax[0]-bmin[0]), float(bmax[1]-bmin[1]), float(bmax[2]-bmin[2])] if (bmin and bmax) else [3.0, 2.5, 6.0]
            snap_data = {
                "my_unit": {"short_name": vname, "unit_id": 1, "state": 0, "team": 1, "unit_type": "air", "is_air": True},
                "all_units": live_units_sample,
                "bbox": {"units": [{"short_name": vname, "dim": dim}]},
                "ballistics": {"speed": 850.0, "mass": 0.05, "caliber": 0.0127, "cx": 0.3},
                "ground_mov": {},
                "pos": pos,
                "bbox_min": bmin,
                "bbox_max": bmax,
                "unit_type": "air",
                "captured_at": time.time(),
            }
            controller.snapshot_db.save_snapshot(
                name=saved_name,
                vehicle_name=vname,
                vehicle_type="air",
                data_dict=snap_data
            )

        # สลับการผูกยูนิต
        controller.snapshot_db.set_binded_unit(vname)
        self.is_verified = True
        self.verified_message = f"✅ บันทึก Air Snapshot และผูกกับเครื่องบิน '{vname}' เรียบร้อยแล้ว!"

        # ปลดล็อก Step ถัดไป (Step 8: getAirMovements)
        controller.step_completed[6] = True
        controller.step_failed[6] = False
        controller.max_unlocked_step = max(controller.max_unlocked_step, 7)
        controller.btn_next.setEnabled(True)

        if hasattr(controller, "_refresh_snapshots_table"):
            controller._refresh_snapshots_table()

        if hasattr(controller, "_refresh_unit_binding_ui"):
            controller._refresh_unit_binding_ui(reload_step=False)

        controller.lbl_preflight_banner.setText(self.verified_message)
        controller.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
        controller._update_navbar_appearance()

        QMessageBox.information(
            widget,
            "🎉 ผูกยูนิตเครื่องบินสำเร็จ",
            f"บันทึก Air Snapshot สำหรับ '{vname}' และตั้งค่าเป็น Binded Unit เรียบร้อยแล้ว!\n\n"
            f"ระบบปลดล็อกขั้นตอนที่ 8 (getAirMovements) และ 9 (getTickrate) ให้แล้ว คุณสามารถกด [Confirm & Next] เพื่อไปต่อได้ทันที"
        )
        controller._load_step(6)

    def capture_snapshot_from_step(self, controller, parent_widget=None):
        return self.capture_air_snapshot(controller, parent_widget or controller)

    def build_custom_widget(self, parent_widget, controller=None):
        widget = QWidget(parent_widget)
        main_lay = QVBoxLayout(widget)
        main_lay.setContentsMargins(12, 10, 12, 10)
        main_lay.setSpacing(12)

        # -------------------------------------------------------------
        # 1. Main Transition Dashboard Card
        # -------------------------------------------------------------
        dash_card = QFrame(widget)
        dash_card.setStyleSheet("background-color: #1A1D24; border: 1.5px solid #353B45; border-radius: 10px; padding: 14px;")
        dash_lay = QVBoxLayout(dash_card)
        dash_lay.setSpacing(10)

        # Header Title
        title_box = QHBoxLayout()
        lbl_head = QLabel("✈️ AIR UNIT TRANSITION & BINDING DASHBOARD", dash_card)
        lbl_head.setStyleSheet("color: #61AFEF; font-size: 15px; font-weight: bold; border: none; background: transparent;")
        title_box.addWidget(lbl_head)
        title_box.addStretch()

        self.btn_refresh = QPushButton("🔄 ตรวจสอบสถานะเกมสด", dash_card)
        self.btn_refresh.setCursor(Qt.PointingHandCursor)
        self.btn_refresh.setStyleSheet("background-color: #2D3139; color: #ABB2BF; padding: 4px 12px; border-radius: 4px; font-size: 11px;")
        self.btn_refresh.clicked.connect(lambda: self._update_ui_state(controller))
        title_box.addWidget(self.btn_refresh)
        dash_lay.addLayout(title_box)

        # Comparison Grid: รถถังเดิม vs เครื่องบินใหม่
        grid_lay = QGridLayout()
        grid_lay.setSpacing(10)

        # Left Column: Current in Memory
        left_box = QFrame(dash_card)
        left_box.setStyleSheet("background-color: #21252B; border: 1px solid #3E4451; border-radius: 6px; padding: 8px;")
        l_lay = QVBoxLayout(left_box)
        l_lay.setSpacing(4)
        l_lay.addWidget(QLabel("📍 ยูนิตที่ตรวจพบในเกมขณะนี้:", left_box))
        self.lbl_cur_veh = QLabel("กำลังตรวจจับ...", left_box)
        self.lbl_cur_veh.setStyleSheet("font-size: 14px; font-weight: bold; color: #FFFFFF;")
        l_lay.addWidget(self.lbl_cur_veh)
        self.lbl_cur_type = QLabel("Type: Unknown", left_box)
        self.lbl_cur_type.setStyleSheet("font-size: 12px; color: #ABB2BF;")
        l_lay.addWidget(self.lbl_cur_type)
        grid_lay.addWidget(left_box, 0, 0)

        # Center Arrow
        lbl_arrow = QLabel("➔", dash_card)
        lbl_arrow.setAlignment(Qt.AlignCenter)
        lbl_arrow.setStyleSheet("font-size: 24px; font-weight: bold; color: #61AFEF; border: none; background: transparent;")
        grid_lay.addWidget(lbl_arrow, 0, 1)

        # Right Column: Target Requirement
        right_box = QFrame(dash_card)
        right_box.setStyleSheet("background-color: #21252B; border: 1px solid #3E4451; border-radius: 6px; padding: 8px;")
        r_lay = QVBoxLayout(right_box)
        r_lay.setSpacing(4)
        r_lay.addWidget(QLabel("🎯 ข้อกำหนดสำหรับขั้นตอนถัดไป:", right_box))
        lbl_req_veh = QLabel("เครื่องบิน / เฮลิคอปเตอร์ (Air Unit)", right_box)
        lbl_req_veh.setStyleSheet("font-size: 14px; font-weight: bold; color: #61AFEF;")
        r_lay.addWidget(lbl_req_veh)
        lbl_req_mode = QLabel("ต้องอยู่ในโหมด Test Drive (พร้อมบิน)", right_box)
        lbl_req_mode.setStyleSheet("font-size: 12px; color: #98C379;")
        r_lay.addWidget(lbl_req_mode)
        grid_lay.addWidget(right_box, 0, 2)

        dash_lay.addLayout(grid_lay)

        # Live Status Alert Banner
        self.lbl_status_banner = QLabel("กำลังตรวจสอบสถานะยูนิต...", dash_card)
        self.lbl_status_banner.setWordWrap(True)
        self.lbl_status_banner.setStyleSheet("padding: 8px 12px; border-radius: 6px; font-weight: bold; font-size: 12px;")
        dash_lay.addWidget(self.lbl_status_banner)

        main_lay.addWidget(dash_card)

        # -------------------------------------------------------------
        # 2. Step-by-Step Guidance Card
        # -------------------------------------------------------------
        guide_card = QFrame(widget)
        guide_card.setStyleSheet("background-color: #16181D; border: 1px solid #282C34; border-radius: 8px; padding: 10px;")
        g_lay = QVBoxLayout(guide_card)
        g_lay.setSpacing(4)

        lbl_guide_title = QLabel("📋 วิธีการสลับเป็นเครื่องบินในเกม War Thunder:", guide_card)
        lbl_guide_title.setStyleSheet("font-weight: bold; color: #E5C07B; font-size: 12px; border: none; background: transparent;")
        g_lay.addWidget(lbl_guide_title)

        steps_text = (
            "1️⃣  กดปุ่ม ESC ออกจากฉาก Test Drive รถถัง กลับสู่หน้า Hangar\n"
            "2️⃣  เลือกเครื่องบินหรือเฮลิคอปเตอร์ลำใดก็ได้ในโรงเก็บเครื่องบิน\n"
            "3️⃣  คลิกขวาที่ตัวเครื่องบินแล้วกด 'Test Flight' (ทดลองบิน)\n"
            "4️⃣  เมื่อเกิดตัวเป็นเครื่องบินแล้ว แถบสถานะด้านบนจะเปลี่ยนเป็น สีเขียว ทันที\n"
            "5️⃣  กดปุ่มสีส้มด้านล่าง [➕ บันทึก Air Snapshot & ผูกยูนิต] เพื่อบันทึกและปลดล็อกขั้นตอนถัดไป"
        )
        lbl_steps = QLabel(steps_text, guide_card)
        lbl_steps.setStyleSheet("color: #ABB2BF; font-size: 11px; line-height: 1.5; border: none; background: transparent;")
        g_lay.addWidget(lbl_steps)

        main_lay.addWidget(guide_card)

        # -------------------------------------------------------------
        # 3. Action Buttons Row
        # -------------------------------------------------------------
        btn_bar = QHBoxLayout()
        self.btn_add_snap = QPushButton("➕ บันทึก Air Snapshot & ผูกยูนิต (Bind Air Unit)", widget)
        self.btn_add_snap.setCursor(Qt.PointingHandCursor)
        self.btn_add_snap.setStyleSheet("background-color: #E65100; color: white; font-weight: bold; padding: 10px 24px; font-size: 13px; border-radius: 6px;")
        self.btn_add_snap.clicked.connect(lambda: self.capture_air_snapshot(controller, widget))

        btn_bar.addStretch()
        btn_bar.addWidget(self.btn_add_snap)
        main_lay.addLayout(btn_bar)

        # Initial UI update
        self._update_ui_state(controller)

        # Timer คอยตรวจจับสถานะ (1 Hz)
        self.poll_timer = QTimer(widget)
        self.poll_timer.timeout.connect(lambda: self._update_ui_state(controller))
        self.poll_timer.start(1000)

        return widget

    def _update_ui_state(self, controller):
        if not controller or not controller.game_ctx:
            return

        game_ctx = controller.game_ctx
        game_ctx.refresh()
        cur_type = (game_ctx.current_unit_type or "").lower()
        cur_name = game_ctx.current_unit_name or "Unknown"

        self.lbl_cur_veh.setText(cur_name)

        if not game_ctx.is_connected or not game_ctx.my_unit_ptr:
            self.lbl_cur_type.setText("Type: Not Detected")
            self.lbl_status_banner.setText("⚠️ ยังไม่พบ Player Unit ใน Memory — กรุณาเข้าเกม Test Drive")
            self.lbl_status_banner.setStyleSheet("background-color: #3D3523; color: #E5C07B; border: 1px solid #C68228; border-radius: 6px; padding: 8px 12px; font-weight: bold;")
            self.btn_add_snap.setEnabled(False)
            self.btn_add_snap.setStyleSheet("background-color: #3B4048; color: #5C6370; font-weight: bold; padding: 10px 24px; font-size: 13px; border-radius: 6px;")
        elif cur_type == "air":
            self.lbl_cur_type.setText("Type: AIR UNIT ✈️")
            self.lbl_cur_type.setStyleSheet("font-size: 12px; color: #98C379; font-weight: bold;")
            self.lbl_status_banner.setText(f"🟢 ตรวจพบเครื่องบินพร้อมใช้งาน: '{cur_name}' [AIR UNIT] — สามารถกดปุ่มบันทึกและผูกยูนิตได้ทันที!")
            self.lbl_status_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32; border-radius: 6px; padding: 8px 12px; font-weight: bold;")
            self.btn_add_snap.setEnabled(True)
            self.btn_add_snap.setStyleSheet("background-color: #2E7D32; color: white; font-weight: bold; padding: 10px 24px; font-size: 13px; border-radius: 6px;")
        else:
            self.lbl_cur_type.setText("Type: GROUND UNIT 🚜")
            self.lbl_cur_type.setStyleSheet("font-size: 12px; color: #E06C75; font-weight: bold;")
            self.lbl_status_banner.setText(f"⚠️ ปัจจุบันตรวจพบรถถัง: '{cur_name}' — กรุณากลับหน้า Hangar แล้วเข้า Test Flight ด้วยเครื่องบิน")
            self.lbl_status_banner.setStyleSheet("background-color: #3D2323; color: #E06C75; border: 1px solid #C62828; border-radius: 6px; padding: 8px 12px; font-weight: bold;")
            self.btn_add_snap.setEnabled(False)
            self.btn_add_snap.setStyleSheet("background-color: #3B4048; color: #5C6370; font-weight: bold; padding: 10px 24px; font-size: 13px; border-radius: 6px;")

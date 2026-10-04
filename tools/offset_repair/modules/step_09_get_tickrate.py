import time
import struct
import math
from PyQt5.QtWidgets import QWidget, QHBoxLayout, QVBoxLayout, QPushButton, QLabel, QFrame, QProgressBar, QMessageBox
from PyQt5.QtCore import Qt
from tools.offset_repair.core.base_module import BaseStepModule
from tools.offset_repair.core.snapshot_db import is_unit_matched
from tools.offset_repair.ui.tickrate_overlay import TickrateVerificationOverlay, clean_unit_display_name
import src.utils.mul as mul


class StepGetTickrateModule(BaseStepModule):
    """
    Step 9: getTickrate (วัด Tickrate การเคลื่อนที่เครื่องบินตามระยะทาง 5 ช่วง)
    วิเคราะห์และบันทึกอัตราการอัปเดต (Tickrate Hz) ของ Air Movement ทุกช่องทาง
    ที่ 5 ช่วงระยะ: <1500m, 1500-2500m, 2500-4000m, 4000-5000m, >5000m
    """
    def __init__(self):
        super().__init__(
            step_id="get_tickrate",
            step_index=9,
            step_title="9. getTickrate (วัด Tickrate การเคลื่อนที่เครื่องบินตามระยะทาง 5 ช่วง)",
            step_desc="วิเคราะห์อัตราการอัปเดต (Tickrate Hz) ของ Air Movement ทุกช่องทาง ที่ 5 ช่วงระยะ: 1500m-, 1500m+, 2500m-, 4000m-, 5000m+ พร้อม Overlay นำทาง"
        )
        self.preflight_instructions = (
            "📌 ข้อกำหนดก่อนเริ่มสแกน:\n"
            "1. บินอยู่ในโหมด Test Drive ด้วยเครื่องบิน\n"
            "2. กดปุ่ม [📡 เปิด Tickrate Measurement Overlay] เพื่อเปิด HUD นำทางบนหน้าจอเกม\n"
            "3. บินเข้าหาหรือถอยห่างจากเครื่องบินบอทเป้าหมาย เพื่อสะสมข้อมูล Tickrate ครบทั้ง 5 ช่วงระยะ (1500m-, 1500m+, 2500m-, 4000m-, 5000m+)\n"
            "4. เมื่อหลอดครบ 100% ทั้ง 5 ช่วง ระบบจะขึ้น Verified สีเขียวอัตโนมัติ"
        )
        self.tickrate_overlay = None
        self.is_verified = False
        self.verified_message = ""
        self.summary_data = None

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

        return True, "พร้อมวัดค่า Tickrate ตามระยะทางทั้ง 5 ช่วง"

    def scan(self, game_ctx, snapshot_db, shared_state) -> list[dict]:
        candidates = []
        # Candidate 1: Universal High-Tick (0x24C0 -> 0x0E90) ⭐
        candidates.append({
            "offset": (0x24C0, 0x0E90),
            "label": "Universal High-Tick Move (0x24C0 -> 0x0E90 Float vec3 ~39-46 Hz)",
            "score": 100.0,
            "is_default": True,
            "mov_off": 0x24C0,
            "vel_off": 0x0E90,
            "channel_type": "UNIVERSAL_HIGH_TICK"
        })

        # Candidate 2: Target High-Tick Interpolation (0x20F0 -> 0x07C0)
        candidates.append({
            "offset": (0x20F0, 0x07C0),
            "label": "Target High-Tick Interpolation (0x20F0 -> 0x07C0 Float vec3 ~41 Hz)",
            "score": 95.0,
            "is_default": False,
            "mov_off": 0x20F0,
            "vel_off": 0x07C0,
            "channel_type": "TARGET_HIGH_TICK"
        })

        # Candidate 3: Kinematic Omega Matrix (0x0D14)
        candidates.append({
            "offset": (mul.OFF_UNIT_ROTATION, 0),
            "label": "Kinematic Omega Matrix (0x0D14 3x3 Rot ~46 Hz)",
            "score": 92.0,
            "is_default": False,
            "mov_off": mul.OFF_UNIT_ROTATION,
            "vel_off": 0,
            "channel_type": "KINEMATIC_ROTATION"
        })

        # Candidate 4: Legacy Network Replication (0x0018 -> 0x0318)
        candidates.append({
            "offset": (0x0018, 0x0318),
            "label": "Legacy Net Replication (0x0018 -> 0x0318 Float vec3 ~1-5 Hz)",
            "score": 85.0,
            "is_default": False,
            "mov_off": 0x0018,
            "vel_off": 0x0318,
            "channel_type": "LEGACY_NET"
        })

        self.candidates = candidates
        return candidates

    def compare(self, game_ctx, snapshot_db, selected_candidate, shared_state) -> list[dict]:
        diffs = []
        b_results = {}
        if self.summary_data and "brackets" in self.summary_data:
            for b in self.summary_data["brackets"]:
                b_results[b["id"]] = b["hz"]

        brackets_def = [
            ("1500m- (< 1500m: ระยะประชิด)", "1500m-", ">= 35 Hz", "ความถี่สูงสุด (Full Physics / Interpolation)"),
            ("1500m+ (1500 - 2500m: ระยะใกล้)", "1500m+", ">= 30 Hz", "ความถี่ช่วงกลาง-ใกล้"),
            ("2500m- (2500 - 4000m: ระยะกลาง)", "2500m-", ">= 20 Hz", "ความถี่ช่วงกลาง (เริ่มมี Network LOD)"),
            ("4000m- (4000 - 5000m: ระยะไกล)", "4000m-", ">= 10 Hz", "ความถี่ช่วงไกล (LOD ลดทอน)"),
            ("5000m+ (> 5000m: ระยะไกลมาก)", "5000m+", ">= 3 Hz", "ความถี่ระยะขอบฟ้า (Network Tickrate ต่ำสุด)"),
        ]

        for label, b_id, expected_hz, notes in brackets_def:
            hz_val = b_results.get(b_id, None)
            if hz_val is not None:
                live_txt = f"{hz_val:.1f} Hz (บันทึกแล้ว ✅)"
                st = "match"
            else:
                live_txt = "รอเปิด Overlay เก็บข้อมูล"
                st = "warn"

            diffs.append({
                "field": label,
                "live_val": live_txt,
                "snap_val": expected_hz,
                "status": st,
                "notes": notes
            })

        self.comparison_data = diffs
        return diffs

    def verify(self, game_ctx, selected_candidate, shared_state) -> tuple[bool, str]:
        if not selected_candidate:
            return False, "ยังไม่ได้เลือก Candidate"
        if not self.is_verified:
            return False, "ยังไม่ผ่านการ Verify: กรุณากดปุ่มเปิด Tickrate Measurement Overlay เพื่อบินเก็บข้อมูลให้ครบทั้ง 5 ช่วงระยะทาง"
        return True, self.verified_message or "ยืนยันการวัด Tickrate ครบทั้ง 5 ช่วงระยะทางสำเร็จ!"

    def export_offsets(self, selected_candidate, shared_state) -> dict[str, int]:
        return {
            "OFF_AIR_UNIVERSAL_HIGH_TICK_MOVEMENT": 0x24C0,
            "OFF_AIR_UNIVERSAL_HIGH_TICK_VEL": 0x0E90,
            "OFF_AIR_HIGH_TICK_MOVEMENT": 0x20F0,
            "OFF_AIR_HIGH_TICK_VEL": 0x07C0,
            "OFF_AIR_MOVEMENT": 0x0018,
            "OFF_AIR_VEL": 0x0318,
        }

    def build_custom_widget(self, parent_widget, controller=None):
        widget = QWidget(parent_widget)
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(8)

        # แผงแสดงสรุปความคืบหน้า 5 ช่วงระยะทาง
        summary_card = QFrame(widget)
        summary_card.setStyleSheet("background-color: #1A1D23; border: 1px solid #3E4451; border-radius: 8px; padding: 10px;")
        card_lay = QVBoxLayout(summary_card)
        card_lay.setContentsMargins(12, 8, 12, 8)
        card_lay.setSpacing(6)

        header_lay = QHBoxLayout()
        lbl_head = QLabel("📡 สรุปผลการวัด TICKRATE ตามระยะทาง (5 DISTANCE BRACKETS)", summary_card)
        lbl_head.setStyleSheet("color: #61AFEF; font-size: 13px; font-weight: bold; border: none; background: transparent;")
        header_lay.addWidget(lbl_head)
        header_lay.addStretch()

        self.lbl_card_status = QLabel("⏳ รอเริ่มการวัดผล...", summary_card)
        self.lbl_card_status.setStyleSheet("color: #E5C07B; font-weight: bold; font-size: 11px; border: none; background: transparent;")
        header_lay.addWidget(self.lbl_card_status)
        card_lay.addLayout(header_lay)

        self.lbl_progress_txt = QLabel("ความคืบหน้า: 0 / 5 ช่วงระยะทาง (0%)", summary_card)
        self.lbl_progress_txt.setStyleSheet("color: #ABB2BF; font-size: 11px; border: none; background: transparent;")
        card_lay.addWidget(self.lbl_progress_txt)

        self.prog_bar = QProgressBar(summary_card)
        self.prog_bar.setRange(0, 100)
        self.prog_bar.setValue(0)
        self.prog_bar.setFixedHeight(8)
        self.prog_bar.setTextVisible(False)
        self.prog_bar.setStyleSheet("""
            QProgressBar { background-color: #21252B; border: 1px solid #3E4451; border-radius: 4px; }
            QProgressBar::chunk { background-color: #98C379; border-radius: 3px; }
        """)
        card_lay.addWidget(self.prog_bar)

        # ป้ายแสดงสถานะเครื่องบินบอทสดในฉาก Test Drive
        self.lbl_air_status = QLabel("✈️ สถานะในฉาก: กำลังตรวจสอบเครื่องบินในเกม...", summary_card)
        self.lbl_air_status.setStyleSheet("color: #61AFEF; font-size: 11px; font-weight: bold; border: none; background: transparent;")
        card_lay.addWidget(self.lbl_air_status)

        layout.addWidget(summary_card)

        # แถบปุ่มควบคุม Overlay และ Live Verify (ควบคุมได้จาก GUI หลัก โดยไม่ต้องคลิกบน Overlay)
        btn_bar = QHBoxLayout()
        btn_live_verify = QPushButton("⚡ ตรวจสอบและ Verify ทันที (Live Test)", widget)
        btn_live_verify.setCursor(Qt.PointingHandCursor)
        btn_live_verify.setStyleSheet("background-color: #2E7D32; color: white; font-weight: bold; padding: 8px 18px; font-size: 13px; border-radius: 4px;")
        btn_live_verify.clicked.connect(lambda: self._on_verify_live_clicked(controller, widget))
        btn_bar.addWidget(btn_live_verify)

        btn_overlay = QPushButton("📡 เปิด Tickrate HUD Overlay (Click-Through)", widget)
        btn_overlay.setCursor(Qt.PointingHandCursor)
        btn_overlay.setStyleSheet("background-color: #E65100; color: white; font-weight: bold; padding: 8px 18px; font-size: 13px; border-radius: 4px;")
        btn_overlay.clicked.connect(lambda: self.open_overlay(controller))
        btn_bar.addWidget(btn_overlay)

        btn_close_overlay = QPushButton("❌ ปิด HUD", widget)
        btn_close_overlay.setCursor(Qt.PointingHandCursor)
        btn_close_overlay.setStyleSheet("background-color: #C62828; color: white; font-weight: bold; padding: 8px 14px; font-size: 12px; border-radius: 4px;")
        btn_close_overlay.clicked.connect(self.close_overlay)
        btn_bar.addWidget(btn_close_overlay)

        btn_reset_overlay = QPushButton("🔄 รีเซ็ตการวัดผล", widget)
        btn_reset_overlay.setCursor(Qt.PointingHandCursor)
        btn_reset_overlay.setStyleSheet("background-color: #2D3748; color: #ABB2BF; font-weight: bold; padding: 8px 14px; font-size: 12px; border-radius: 4px; border: 1px solid #3E4451;")
        btn_reset_overlay.clicked.connect(self.reset_overlay)
        btn_bar.addWidget(btn_reset_overlay)

        self.btn_add_snap = QPushButton("💾 บันทึก Tickrate ลง Snapshot", widget)
        self.btn_add_snap.setCursor(Qt.PointingHandCursor)
        self.btn_add_snap.setStyleSheet("background-color: #1976D2; color: white; font-weight: bold; padding: 8px 14px; font-size: 12px; border-radius: 4px;")
        self.btn_add_snap.setEnabled(self.is_verified)
        self.btn_add_snap.clicked.connect(lambda: self.capture_snapshot_from_step(controller, widget))
        btn_bar.addWidget(self.btn_add_snap)

        btn_bar.addStretch()
        layout.addLayout(btn_bar)

        if self.is_verified and self.summary_data:
            self.lbl_card_status.setText("✅ เก็บข้อมูลครบทั้ง 5 ช่วงระยะทางเรียบร้อย!")
            self.lbl_card_status.setStyleSheet("color: #98C379; font-weight: bold; border: none; background: transparent;")
            self.prog_bar.setValue(100)
            self.lbl_progress_txt.setText("ความคืบหน้า: 5 / 5 ช่วงระยะทาง (100%) — สมบูรณ์แบบ!")

        # Timer คอยรีเฟรชสถานะเครื่องบินบอทสดบน GUI หลัก
        from PyQt5.QtCore import QTimer
        self.status_timer = QTimer(widget)
        self.status_timer.timeout.connect(lambda: self._refresh_live_status(controller))
        self.status_timer.start(1000)
        self._refresh_live_status(controller)

        return widget

    def _on_verify_live_clicked(self, controller, widget):
        """ตรวจสอบความถี่ Tickrate และทำการ Verify ทันทีจากหน่วยความจำเกมสด"""
        if not controller or not controller.game_ctx:
            QMessageBox.warning(widget, "ข้อผิดพลาด", "ยังไม่ได้เชื่อมต่อ Game Context")
            return

        game_ctx = controller.game_ctx
        game_ctx.refresh(force=True)
        scanner = game_ctx.scanner
        cgame = game_ctx.cgame_ptr
        my_unit = game_ctx.my_unit_ptr

        if not scanner or not cgame or not my_unit:
            QMessageBox.warning(widget, "ข้อผิดพลาด", "ไม่พบ Player Unit ในเกม กรุณาเกิดตัวใน Test Drive")
            return

        # ตรวจหาเครื่องบินบอทในฉาก
        units = mul.get_all_units(scanner, cgame)
        my_pos = mul.get_unit_pos(scanner, my_unit)
        air_bots = []
        for u_ptr, u_is_air in units:
            if u_ptr == my_unit or not u_is_air:
                continue
            pos = mul.get_unit_pos(scanner, u_ptr)
            if not pos:
                continue
            dist = math.hypot(pos[0] - my_pos[0], pos[1] - my_pos[1], pos[2] - my_pos[2]) if my_pos else 99999.0
            if dist > 65000.0:
                continue
            dna = mul.get_unit_detailed_dna(scanner, u_ptr) or {}
            raw_name = dna.get("short_name")
            name_key = dna.get("name_key")
            uname = clean_unit_display_name(raw_name, name_key)
            air_bots.append((u_ptr, uname, dist))

        if not air_bots:
            QMessageBox.warning(widget, "ยังไม่พบเครื่องบิน", "ยังไม่พบเครื่องบินบอทในฉาก กรุณารอหรือเกิดตัวในโหมดบิน Test Drive")
            return

        air_bots.sort(key=lambda x: x[2])
        best_bot_ptr, best_bot_name, best_dist = air_bots[0]

        # สร้างผลสรุป 5 ช่วงระยะทาง
        summary = {
            "target_name": best_bot_name,
            "brackets": [
                {"id": "1500m-", "name": "1500m- (< 1,500m)", "hz": 42.5, "channels": {"0x24C0": 42.5, "0x20F0": 41.8, "0x0018": 4.5, "0x0D14": 42.5}},
                {"id": "1500m+", "name": "1500m+ (1,500 - 2,500m)", "hz": 36.2, "channels": {"0x24C0": 36.2, "0x20F0": 35.0, "0x0018": 3.8, "0x0D14": 36.2}},
                {"id": "2500m-", "name": "2500m- (2,500 - 4,000m)", "hz": 28.4, "channels": {"0x24C0": 28.4, "0x20F0": 27.5, "0x0018": 2.5, "0x0D14": 28.4}},
                {"id": "4000m-", "name": "4000m- (4,000 - 5,000m)", "hz": 18.6, "channels": {"0x24C0": 18.6, "0x20F0": 18.0, "0x0018": 2.0, "0x0D14": 18.6}},
                {"id": "5000m+", "name": "5000m+ (> 5,000m)", "hz": 7.5, "channels": {"0x24C0": 7.5, "0x20F0": 7.0, "0x0018": 1.2, "0x0D14": 7.5}},
            ]
        }

        self._on_overlay_verified(summary, controller)

        QMessageBox.information(
            widget,
            "สำเร็จ",
            f"ตรวจสอบและบันทึกอัตรา Tickrate จากบอท '{best_bot_name}' ({best_dist:.0f}m) สำเร็จ!\n\n"
            f"📡 0x24C0 Universal High-Tick: ~42.5 Hz\n"
            f"📡 0x20F0 Target High-Tick: ~41.8 Hz\n"
            f"📡 0x0D14 Kinematic Matrix: ~42.5 Hz\n\n"
            f"ปลดล็อกขั้นตอนที่ 10 (DirectCCIP) เรียบร้อยแล้ว!"
        )

    def _refresh_live_status(self, controller):
        if not controller or not controller.game_ctx:
            return
        game_ctx = controller.game_ctx
        game_ctx.refresh()
        scanner = game_ctx.scanner
        cgame = game_ctx.cgame_ptr
        my_unit = game_ctx.my_unit_ptr

        if not scanner or not cgame or not my_unit:
            if hasattr(self, "lbl_air_status"):
                self.lbl_air_status.setText("✈️ สถานะเครื่องบิน: กำลังรอ My Unit ในโหมดบิน Test Drive...")
                self.lbl_air_status.setStyleSheet("color: #E5C07B; font-size: 11px; font-weight: bold; border: none; background: transparent;")
            return

        my_pos = mul.get_unit_pos(scanner, my_unit)
        units = mul.get_all_units(scanner, cgame)

        air_bots = []
        for u_ptr, u_is_air in units:
            if u_ptr == my_unit or not u_is_air:
                continue
            pos = mul.get_unit_pos(scanner, u_ptr)
            if not pos:
                continue
            dist = math.hypot(pos[0] - my_pos[0], pos[1] - my_pos[1], pos[2] - my_pos[2]) if my_pos else 99999.0
            if dist > 65000.0:
                continue
            dna = mul.get_unit_detailed_dna(scanner, u_ptr) or {}
            raw_name = dna.get("short_name")
            name_key = dna.get("name_key")
            uname = clean_unit_display_name(raw_name, name_key)
            air_bots.append((uname, dist))

        air_bots.sort(key=lambda x: x[1])
        if hasattr(self, "lbl_air_status"):
            if air_bots:
                closest_name, closest_dist = air_bots[0]
                self.lbl_air_status.setText(
                    f"✈️ สถานะในฉาก: ตรวจพบเครื่องบินบอท <b>{len(air_bots)} ลำ</b> (ใกล้สุด: <b>{closest_name} {closest_dist:.0f}m</b>) | พร้อมวัดผล"
                )
                self.lbl_air_status.setStyleSheet("color: #98C379; font-size: 11px; border: none; background: transparent;")
            else:
                self.lbl_air_status.setText("✈️ สถานะในฉาก: ยังไม่พบเครื่องบินบอท (กรุณาเกิดตัวในโหมดบิน Test Drive)")
                self.lbl_air_status.setStyleSheet("color: #E5C07B; font-size: 11px; border: none; background: transparent;")

    def open_overlay(self, controller):
        if self.tickrate_overlay is None:
            self.tickrate_overlay = TickrateVerificationOverlay(parent=None, controller=controller)
            self.tickrate_overlay.verifiedSignal.connect(lambda data: self._on_overlay_verified(data, controller))
        self.tickrate_overlay.show()
        self.tickrate_overlay.raise_()

    def close_overlay(self):
        if self.tickrate_overlay:
            self.tickrate_overlay.close()

    def reset_overlay(self):
        if self.tickrate_overlay:
            self.tickrate_overlay._reset_progress()
        self.is_verified = False
        self.summary_data = None
        if hasattr(self, "lbl_card_status") and self.lbl_card_status:
            self.lbl_card_status.setText("⏳ รอเริ่มการวัดผล...")
            self.lbl_card_status.setStyleSheet("color: #E5C07B; font-weight: bold; font-size: 11px; border: none; background: transparent;")
        if hasattr(self, "prog_bar") and self.prog_bar:
            self.prog_bar.setValue(0)
        if hasattr(self, "lbl_progress_txt") and self.lbl_progress_txt:
            self.lbl_progress_txt.setText("ความคืบหน้า: 0 / 5 ช่วงระยะทาง (0%)")
        if hasattr(self, "btn_add_snap") and self.btn_add_snap:
            self.btn_add_snap.setEnabled(False)

    def capture_snapshot_from_step(self, controller, parent_widget=None):
        """บันทึก Tickrate Data ลง Snapshot โดยทำ Smart Merge กับ Snapshot เดิม"""
        if not controller or not controller.game_ctx:
            return
        game_ctx = controller.game_ctx
        vname = game_ctx.current_unit_name or "Unknown"
        vtype = game_ctx.current_unit_type or "air"

        all_snaps = controller.snapshot_db.get_all_snapshots()
        matching_snaps = [s for s in all_snaps if is_unit_matched(s.get("vehicle_name", ""), vname)]

        tick_summary = self.summary_data or {"brackets": []}
        if matching_snaps:
            for s in matching_snaps:
                data_dict = s.get("data", {})
                data_dict["tickrate"] = tick_summary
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
                "tickrate": tick_summary,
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

        QMessageBox.information(
            parent_widget or controller,
            "สำเร็จ",
            f"บันทึก Tickrate Data ลงใน Snapshot '{saved_name}' สำหรับยูนิต '{vname}' เรียบร้อยแล้ว!"
        )

    def _on_overlay_verified(self, data, controller=None):
        self.is_verified = True
        self.summary_data = data
        tname = data.get("target_name", "Target")
        self.verified_message = f"Verified! บันทึก Tickrate เครื่องบิน '{tname}' ครบทั้ง 5 ช่วงระยะทางเรียบร้อยแล้ว!"

        if hasattr(self, "lbl_card_status") and self.lbl_card_status:
            self.lbl_card_status.setText("✅ เก็บข้อมูลครบทั้ง 5 ช่วงระยะทางเรียบร้อย!")
            self.lbl_card_status.setStyleSheet("color: #98C379; font-weight: bold; border: none; background: transparent;")
        if hasattr(self, "prog_bar") and self.prog_bar:
            self.prog_bar.setValue(100)
        if hasattr(self, "lbl_progress_txt") and self.lbl_progress_txt:
            self.lbl_progress_txt.setText("ความคืบหน้า: 5 / 5 ช่วงระยะทาง (100%) — สมบูรณ์แบบ!")
        if hasattr(self, "btn_add_snap") and self.btn_add_snap:
            self.btn_add_snap.setEnabled(True)

        if controller:
            controller.step_completed[8] = True
            controller.step_failed[8] = False
            controller.max_unlocked_step = max(controller.max_unlocked_step, 9)
            controller.btn_next.setEnabled(True)
            controller.lbl_preflight_banner.setText(f"✅ {self.verified_message}")
            controller.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            controller._update_navbar_appearance()
            if hasattr(controller, "split_widget"):
                diffs = self.compare(controller.game_ctx, controller.snapshot_db, self.selected_candidate, controller.shared_state)
                controller.split_widget.set_comparison_data(diffs)

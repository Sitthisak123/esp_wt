import struct
import math
from PyQt5.QtWidgets import QWidget, QHBoxLayout, QPushButton, QLabel, QMessageBox
from tools.offset_repair.core.base_module import BaseStepModule
from tools.offset_repair.ui.ccip_overlay import CCIPVerificationOverlay
import src.utils.mul as mul


class StepDirectCCIPModule(BaseStepModule):
    """
    Step 10: DirectCCIP (สแกน & ยืนยันจุดตกกระทบอาวุธ CCIP)
    สแกนหา OFF_CCIP_IMPACT และใช้ CCIP Guide Overlay แสดง ESP กล่องเป้าหมายภาคพื้นดิน
    พร้อมกากบาท Direct CCIP บนหน้าจอเกม เมื่อบินก้มหัวเล็งจนจุดตกทับเป้าหมายจะ Verified อัตโนมัติ
    """
    def __init__(self):
        super().__init__(
            step_id="direct_ccip",
            step_index=10,
            step_title="10. DirectCCIP (สแกน & ยืนยันจุดตกกระทบอาวุธ CCIP)",
            step_desc="สแกนหา OFF_CCIP_IMPACT และใช้ Overlay แสดง ESP เป้าหมายภาคพื้นดินเพื่อทดสอบจุดตกกระทบ Direct CCIP"
        )
        self.preflight_instructions = (
            "📌 ข้อกำหนดก่อนเริ่มสแกน:\n"
            "1. เข้า Test Drive ด้วยเครื่องบินหรือเฮลิคอปเตอร์ที่มีระบบอาวุธทิ้งระเบิดหรือจรวด (CCIP)\n"
            "2. กดปุ่ม [🎯 เปิด CCIP Guide Overlay] เพื่อเปิดหน้าต่างช่วยเล็งบนหน้าจอเกม\n"
            "3. บินก้มหัวเล็งให้กากบาทจุดตก CCIP เคลื่อนที่เข้าใกล้เป้าหมายบอทภาคพื้นดินจนระบบขึ้น Verified สีเขียว"
        )
        self.ccip_overlay = None
        self.is_verified = False
        self.verified_message = ""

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

        return True, "พร้อมทดสอบจุดตกกระทบ DirectCCIP"

    def scan(self, game_ctx, snapshot_db, shared_state) -> list[dict]:
        candidates = []
        # Candidate 1: ค่ามาตรฐานจาก mul.py
        candidates.append({
            "offset": mul.OFF_CCIP_IMPACT,
            "label": f"Primary CCIP Impact ({hex(mul.OFF_CCIP_IMPACT)})",
            "score": 98.0,
            "is_default": True,
            "ccip_off": mul.OFF_CCIP_IMPACT,
        })

        # Alternative offsets สำหรับ CCIP ใน Dagor Engine
        for alt_ccip in [0x1CBC, 0x117C, 0x114C, 0x111C, 0x10EC, 0x1C9C, 0x1D2C]:
            candidates.append({
                "offset": alt_ccip,
                "label": f"Alternative CCIP Impact ({hex(alt_ccip)})",
                "score": 85.0,
                "is_default": False,
                "ccip_off": alt_ccip,
            })

        self.candidates = candidates
        return candidates

    def compare(self, game_ctx, snapshot_db, selected_candidate, shared_state) -> list[dict]:
        diffs = []
        ccip_off = selected_candidate.get("ccip_off", mul.OFF_CCIP_IMPACT) if selected_candidate else mul.OFF_CCIP_IMPACT

        diffs.append({
            "field": f"DirectCCIP Impact Offset ({hex(ccip_off)})",
            "live_val": self.verified_message if self.is_verified else "รอเปิด Overlay ทดสอบการเล็งเป้าหมาย",
            "snap_val": hex(mul.OFF_CCIP_IMPACT),
            "status": "match" if self.is_verified else "warn",
            "notes": "เวกเตอร์พิกัดจุดตกกระทบของระเบิด/จรวดบนพื้นดิน"
        })

        diffs.append({
            "field": "CCIP Verification Mode",
            "live_val": "Proximity Target Lock + Impact Crosshair",
            "snap_val": "Auto Verified on Target Hit",
            "status": "match" if self.is_verified else "warn",
            "notes": "ตรวจสอบเมื่อจุดตกเข้าใกล้เป้าหมาย <= 15m"
        })

        self.comparison_data = diffs
        return diffs

    def verify(self, game_ctx, selected_candidate, shared_state) -> tuple[bool, str]:
        if not selected_candidate:
            return False, "ยังไม่ได้เลือก Candidate"
        if not self.is_verified:
            return False, "ยังไม่ผ่านการ Verify: กรุณากดปุ่มเปิด CCIP Guide Overlay เพื่อบินเล็งเป้าหมายจนขึ้น Verified สีเขียว"
        return True, self.verified_message or "ยืนยันค่า DirectCCIP ผ่านการทดสอบกับเป้าหมายจริงสำเร็จ!"

    def export_offsets(self, selected_candidate, shared_state) -> dict[str, int]:
        cand = selected_candidate or {}
        return {
            "OFF_CCIP_IMPACT": cand.get("ccip_off", mul.OFF_CCIP_IMPACT),
        }

    def build_custom_widget(self, parent_widget, controller=None):
        widget = QWidget(parent_widget)
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(10, 6, 10, 6)

        lbl_status = QLabel("🎯 เปิด Guide Overlay เพื่อบินเล็งเป้าหมายบอทใน Test Drive", widget)
        lbl_status.setStyleSheet("color: #ABB2BF; font-weight: bold; font-size: 12px;")

        btn_overlay = QPushButton("🎯 เปิด CCIP Guide Overlay (ESP + จุดตก)", widget)
        btn_overlay.setCursor(Qt.PointingHandCursor)
        btn_overlay.setStyleSheet("background-color: #E65100; color: white; font-weight: bold; padding: 7px 18px; border-radius: 4px; font-size: 12px;")

        def _on_click():
            if self.ccip_overlay is None:
                self.ccip_overlay = CCIPVerificationOverlay()
                self.ccip_overlay.verifiedSignal.connect(lambda data: self._on_ccip_verified(data, controller))
            cand = self.selected_candidate or (self.candidates[0] if self.candidates else {})
            self.ccip_overlay.set_context(controller.game_ctx if controller else None, cand)
            self.ccip_overlay.start_overlay()

        btn_overlay.clicked.connect(_on_click)
        layout.addWidget(lbl_status)
        layout.addStretch()
        layout.addWidget(btn_overlay)
        return widget

    def _on_ccip_verified(self, data, controller=None):
        self.is_verified = True
        tname = data.get("target", "TargetUnit")
        delta = data.get("delta_m", 0)
        self.verified_message = f"Verified! จุดตกกระทบเข้าใกล้เป้าหมาย '{tname}' (Diff: {delta:.1f}m)"

        if controller:
            controller.step_completed[9] = True
            controller.step_failed[9] = False
            controller.max_unlocked_step = max(controller.max_unlocked_step, 10)
            controller.btn_next.setEnabled(True)
            controller.lbl_preflight_banner.setText(f"✅ {self.verified_message}")
            controller.lbl_preflight_banner.setStyleSheet("background-color: #1E3A24; color: #98C379; border: 1px solid #2E7D32;")
            controller._update_navbar_appearance()
            if hasattr(controller, "split_widget"):
                diffs = self.compare(controller.game_ctx, controller.snapshot_db, self.selected_candidate, controller.shared_state)
                controller.split_widget.set_comparison_data(diffs)

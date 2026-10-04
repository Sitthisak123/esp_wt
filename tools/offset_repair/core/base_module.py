import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)


class BaseStepModule:
    """
    Abstract Base Module สำหรับทุกขั้นตอนใน Pipeline ของ Offset Repair Tool
    แต่ละไฟล์ใน tools/offset_repair/modules/ จะสืบทอดจากคลาสนี้
    """
    def __init__(self, step_id, step_index, step_title, step_desc):
        self.step_id = step_id
        self.step_index = step_index
        self.step_title = step_title
        self.step_desc = step_desc
        self.preflight_instructions = ""
        self.candidates = []
        self.selected_candidate = None
        self.comparison_data = []
        self.is_verified = False
        self.verified_message = ""

    def check_unit_binding(self, game_ctx, snapshot_db) -> tuple[bool, str, str]:
        """
        ตรวจสอบการผูกยูนิต (Unit Binding Guard):
        ยูนิตที่กำลังขับในเกมปัจจุบัน (Live Unit) จะต้องตรงกับยูนิตที่ผูกไว้กับ Snapshot (Binded Unit)
        Return: (is_matched: bool, binded_unit: str, msg: str)
        """
        from tools.offset_repair.core.snapshot_db import is_unit_matched
        cur_name = (game_ctx.current_unit_name or "").strip()
        binded = snapshot_db.get_binded_unit()

        if not binded:
            if cur_name and cur_name != "Unknown":
                return True, cur_name, f"ยังไม่ได้ผูกยูนิตถาวร (สามารถกด Bind '{cur_name}' ได้)"
            return False, "", "ยังไม่มีการผูกยูนิต (Binded Unit) และไม่พบยูนิตในเกม"

        if is_unit_matched(cur_name, binded):
            return True, binded, f"ยูนิตในเกมตรงกับ Snapshot ที่ผูกไว้ ({binded})"
        else:
            return False, binded, f"ยูนิตในเกม ('{cur_name}') ไม่ตรงกับยูนิตที่ผูกไว้ ('{binded}')"

    def check_preflight(self, game_ctx, snapshot_db) -> tuple[bool, str]:
        """
        ตรวจเช็คเงื่อนไขเบื้องต้นก่อนสแกน (เช่น ต้องเข้า Test Drive, ยูนิตต้องตรงกับ Snapshot ที่ผูกไว้)
        Return: (is_ok: bool, message: str)
        """
        if not game_ctx.is_connected:
            return False, "เกมยังไม่ได้เปิด หรือยังไม่พบ Process 'aces'"

        # Unit Binding Check
        ok_bind, binded, bind_msg = self.check_unit_binding(game_ctx, snapshot_db)
        if not ok_bind:
            return False, f"⛔ ล็อคการ Verify: {bind_msg} (ต้องใช้ยูนิตที่ผูกไว้ '{binded}' ในการ Verify Offset เท่านั้น)"

        return True, "พร้อมดำเนินการ"

    def scan(self, game_ctx, snapshot_db, shared_state) -> list[dict]:
        """
        สแกนค้นหา Candidates ใน Memory
        Return: list of candidate dicts
        """
        raise NotImplementedError

    def compare(self, game_ctx, snapshot_db, selected_candidate, shared_state) -> list[dict]:
        """
        เปรียบเทียบข้อมูล Live ในเกมกับ Snapshot ของยูนิตที่ผูกไว้
        Return: list of diff dicts
        """
        raise NotImplementedError

    def verify(self, game_ctx, selected_candidate, shared_state) -> tuple[bool, str]:
        """
        ทดสอบเงื่อนไขยืนยันความถูกต้องของ Candidate
        Return: (is_valid: bool, reason: str)
        """
        if not selected_candidate:
            return False, "ยังไม่ได้เลือก Candidate"
        return True, "ตรวจสอบผ่านเกณฑ์"

    def export_offsets(self, selected_candidate, shared_state) -> dict[str, int]:
        """
        แปลง Candidate ที่เลือกให้เป็น dict ของชื่อตัวแปร Offset และค่า Hex/Int
        ที่จะถูกนำไปบันทึกลง config/offsets.json
        """
        return {}
